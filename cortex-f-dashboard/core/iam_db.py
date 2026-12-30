"""Dual-driver IAM, Single-Session License & Activity Tracking store (SQLite local / PostgreSQL on Vercel)."""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from core.crypto import (
    decrypt_text,
    default_passcode_from_phone,
    encrypt_text,
    hash_secret,
    normalize_phone,
    verify_secret,
)
from core.geocoder import geo_grid_key, parse_user_agent

IST_TZ = timezone(timedelta(hours=5, minutes=30))


def _now_ts() -> float:
    return time.time()


def _fmt_ist(ts: float | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(float(ts), tz=IST_TZ).strftime("%Y-%m-%d %H:%M:%S IST")


class IAMDatabase:
    """
    Relational governance store for:
    - Customers (holding encrypted Cognecto Beta credentials)
    - Users (super_user + phone/last-4 passcode users, single or multi-customer QA)
    - Sessions (strict 1 active session per phone -> LICENSE_CONFLICT eviction)
    - Page Visits (accurate page-by-page dwell tracking)
    - Audit Events (logins, geo denials, license kicks, force logouts)
    """

    def __init__(self, sqlite_path: Path | None = None, database_url: str | None = None) -> None:
        env_url = (
            database_url
            if database_url is not None
            else (os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or "")
        ).strip()
        self.is_postgres = env_url.lower().startswith(("postgres://", "postgresql://"))
        self.database_url = env_url if self.is_postgres else ""
        if sqlite_path is not None:
            self.sqlite_path = Path(sqlite_path)
        elif os.getenv("VERCEL"):
            self.sqlite_path = Path("/tmp/cortex_iam.db")
        else:
            self.sqlite_path = Path(__file__).resolve().parent.parent / "cortex_iam.db"
        self._lock = threading.RLock()
        self._init_schema()
        self._seed_super_user()

    @contextmanager
    def _conn(self) -> Iterator[Any]:
        if self.is_postgres:
            import psycopg  # type: ignore
            from psycopg.rows import dict_row  # type: ignore

            # prepare_threshold=None disables server-side prepared statements for Neon PgBouncer compatibility
            conn = psycopg.connect(
                self.database_url,
                row_factory=dict_row,
                prepare_threshold=None,
                connect_timeout=10,
            )
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        else:
            with self._lock:
                self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(str(self.sqlite_path), timeout=15.0)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA journal_mode = WAL")
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()

    def _sql(self, query: str) -> str:
        return query.replace("?", "%s") if self.is_postgres else query

    def _exec(self, conn: Any, query: str, params: tuple = ()) -> Any:
        cur = conn.cursor()
        cur.execute(self._sql(query), params)
        return cur

    def _fetchone(self, conn: Any, query: str, params: tuple = ()) -> dict[str, Any] | None:
        row = self._exec(conn, query, params).fetchone()
        return dict(row) if row is not None else None

    def _fetchall(self, conn: Any, query: str, params: tuple = ()) -> list[dict[str, Any]]:
        rows = self._exec(conn, query, params).fetchall()
        return [dict(r) for r in rows]

    def _insert_returning_id(self, conn: Any, query: str, params: tuple = ()) -> int:
        if self.is_postgres:
            cur = self._exec(conn, query + " RETURNING id", params)
            row = cur.fetchone()
            return int(row["id"])
        cur = self._exec(conn, query, params)
        return int(cur.lastrowid)

    def _init_schema(self) -> None:
        pk = "SERIAL PRIMARY KEY" if self.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
        flt = "DOUBLE PRECISION" if self.is_postgres else "REAL"
        ddl = [
            f"""
            CREATE TABLE IF NOT EXISTS customers (
                id {pk},
                name TEXT NOT NULL,
                code TEXT NOT NULL UNIQUE,
                beta_username TEXT NOT NULL,
                beta_password_enc TEXT NOT NULL,
                diesel_rate_inr {flt} DEFAULT 98.38,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at {flt} NOT NULL,
                updated_at {flt} NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS users (
                id {pk},
                phone TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                passcode_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'STANDARD',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at {flt} NOT NULL,
                updated_at {flt} NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS user_customers (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
                PRIMARY KEY (user_id, customer_id)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS sessions (
                sid TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                revoke_reason TEXT,
                beta_jwt TEXT,
                beta_jwt_exp {flt},
                login_at {flt} NOT NULL,
                last_seen_at {flt} NOT NULL,
                ended_at {flt},
                ip_address TEXT,
                user_agent TEXT,
                lat {flt},
                lon {flt},
                accuracy_m {flt},
                location_label TEXT,
                revoked_by_ip TEXT,
                revoked_by_lat {flt},
                revoked_by_lon {flt}
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS page_visits (
                id {pk},
                sid TEXT NOT NULL REFERENCES sessions(sid) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
                page TEXT NOT NULL,
                context TEXT,
                entered_at {flt} NOT NULL,
                exited_at {flt},
                duration_sec {flt} NOT NULL DEFAULT 0.0
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS audit_events (
                id {pk},
                event_type TEXT NOT NULL,
                user_id INTEGER,
                phone TEXT,
                full_name TEXT,
                customer_id INTEGER,
                customer_name TEXT,
                sid TEXT,
                ip_address TEXT,
                user_agent TEXT,
                lat {flt},
                lon {flt},
                accuracy_m {flt},
                location_label TEXT,
                meta_json TEXT,
                created_at {flt} NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS geo_cache (
                grid_key TEXT PRIMARY KEY,
                short_label TEXT NOT NULL,
                full_address TEXT NOT NULL,
                updated_at {flt} NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS live_detected_drains (
                drain_key TEXT PRIMARY KEY,
                tenant TEXT NOT NULL,
                vehicle TEXT NOT NULL,
                event TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                date_iso TEXT NOT NULL,
                volume_l {flt} NOT NULL,
                address TEXT NOT NULL,
                class_profile_key TEXT,
                class_label TEXT,
                detected_at {flt} NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS asset_hmr_baselines (
                tenant TEXT NOT NULL,
                asset_id INTEGER NOT NULL,
                asset_name TEXT NOT NULL,
                base_hmr {flt} NOT NULL,
                base_date TEXT NOT NULL,
                notes TEXT DEFAULT '',
                updated_by TEXT DEFAULT '',
                updated_at {flt} NOT NULL,
                PRIMARY KEY (tenant, asset_id)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS asset_daily_fuel_hmr (
                tenant TEXT NOT NULL,
                asset_id INTEGER NOT NULL,
                date_iso TEXT NOT NULL,
                fuel_hmr_hrs {flt} NOT NULL,
                updated_at {flt} NOT NULL,
                PRIMARY KEY (tenant, asset_id, date_iso)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_daily_hmr_tenant_asset ON asset_daily_fuel_hmr(tenant, asset_id, date_iso)",
            "CREATE INDEX IF NOT EXISTS idx_live_drains_tenant_date ON live_detected_drains(tenant, date_iso)",
            "CREATE INDEX IF NOT EXISTS idx_sessions_user_status ON sessions(user_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_sessions_customer_status ON sessions(customer_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_page_visits_sid ON page_visits(sid)",
            "CREATE INDEX IF NOT EXISTS idx_page_visits_user ON page_visits(user_id, entered_at)",
            "CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_events(created_at)",
            "CREATE INDEX IF NOT EXISTS idx_audit_type ON audit_events(event_type)",
        ]
        with self._conn() as conn:
            for stmt in ddl:
                self._exec(conn, stmt)
            # Idempotent migration for existing Neon Postgres / SQLite tables created before location_label
            for tbl in ("sessions", "audit_events"):
                try:
                    if self.is_postgres:
                        self._exec(conn, f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS location_label TEXT")
                    else:
                        cols = {r["name"] for r in self._fetchall(conn, f"PRAGMA table_info({tbl})")}
                        if "location_label" not in cols:
                            self._exec(conn, f"ALTER TABLE {tbl} ADD COLUMN location_label TEXT")
                except Exception:
                    pass

            # Idempotent cleanup of confirmed non-drain sensor-reboot snapback (Fortune Zaxis 370GI-6 2026-12-27 13:45)
            # Always pass LIKE patterns via '?' parameters so psycopg never treats '%' as a format placeholder!
            self._exec(
                conn,
                "DELETE FROM live_detected_drains WHERE UPPER(vehicle) LIKE ? AND start_time LIKE ?",
                ("%ZAXIS 370GI-6%", "2026-12-27 13:4%"),
            )

    def get_cached_geo(self, grid_key: str) -> tuple[str, str] | None:
        with self._conn() as conn:
            row = self._fetchone(conn, "SELECT short_label, full_address FROM geo_cache WHERE grid_key = ?", (grid_key,))
            if not row:
                return None
            return str(row["short_label"]), str(row["full_address"])

    def save_cached_geo(self, grid_key: str, short_label: str, full_address: str) -> None:
        now = _now_ts()
        with self._conn() as conn:
            if self.is_postgres:
                self._exec(
                    conn,
                    """
                    INSERT INTO geo_cache (grid_key, short_label, full_address, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT (grid_key) DO UPDATE SET short_label = EXCLUDED.short_label, full_address = EXCLUDED.full_address, updated_at = EXCLUDED.updated_at
                    """,
                    (grid_key, short_label[:160], full_address[:260], now),
                )
            else:
                self._exec(
                    conn,
                    "INSERT OR REPLACE INTO geo_cache (grid_key, short_label, full_address, updated_at) VALUES (?, ?, ?, ?)",
                    (grid_key, short_label[:160], full_address[:260], now),
                )

    def save_live_drains(self, tenant: str, drains: list[dict[str, Any]]) -> int:
        """Persist raw-LLS live-detected drains (Neon Postgres / SQLite) so unsynced drains never vanish when dates roll forward."""
        if not tenant or not drains:
            return 0
        now = _now_ts()
        saved = 0
        with self._conn() as conn:
            for d in drains:
                if not isinstance(d, dict):
                    continue
                veh = str(d.get("vehicle") or "").strip()
                st = str(d.get("startTime") or "").strip()[:19]
                en = str(d.get("endTime") or st).strip()[:19]
                vol = round(abs(float(d.get("volume") or 0.0)), 1)
                if not veh or len(st) < 10 or vol <= 0:
                    continue
                d_iso = st[:10]
                d_key = f"{tenant.strip().lower()}|{veh.upper()}|{st[:16]}"
                ev_lbl = str(d.get("event") or "Draining (Live Sensor)")[:80]
                addr = str(d.get("address") or "Live LLS Sensor Detection")[:200]
                cpk = str(d.get("classProfileKey") or "")[:40]
                cpl = str(d.get("classLabel") or "")[:80]
                if self.is_postgres:
                    self._exec(
                        conn,
                        """
                        INSERT INTO live_detected_drains
                            (drain_key, tenant, vehicle, event, start_time, end_time, date_iso, volume_l, address, class_profile_key, class_label, detected_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (drain_key) DO UPDATE SET
                            end_time = EXCLUDED.end_time,
                            volume_l = EXCLUDED.volume_l,
                            class_profile_key = EXCLUDED.class_profile_key,
                            class_label = EXCLUDED.class_label
                        """,
                        (d_key, tenant.strip(), veh, ev_lbl, st, en, d_iso, vol, addr, cpk, cpl, now),
                    )
                else:
                    self._exec(
                        conn,
                        """
                        INSERT OR REPLACE INTO live_detected_drains
                            (drain_key, tenant, vehicle, event, start_time, end_time, date_iso, volume_l, address, class_profile_key, class_label, detected_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (d_key, tenant.strip(), veh, ev_lbl, st, en, d_iso, vol, addr, cpk, cpl, now),
                    )
                saved += 1
        return saved

    def list_live_drains(self, tenant: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
        """Return persisted live-detected drains for a tenant within [start_date, end_date]."""
        if not tenant:
            return []
        with self._conn() as conn:
            rows = self._fetchall(
                conn,
                """
                SELECT vehicle, event, start_time, end_time, volume_l, address, class_profile_key, class_label
                FROM live_detected_drains
                WHERE tenant = ? AND date_iso >= ? AND date_iso <= ?
                ORDER BY start_time DESC
                """,
                (tenant.strip(), start_date[:10], end_date[:10]),
            )
            return [
                {
                    "vehicle": r["vehicle"],
                    "event": r["event"],
                    "startTime": r["start_time"],
                    "endTime": r["end_time"],
                    "volume": round(float(r["volume_l"] or 0.0), 1),
                    "address": r["address"] or "Live LLS Sensor Detection",
                    "source": "cortex_live_lls",
                    "classProfileKey": r["class_profile_key"] or "",
                    "classLabel": r["class_label"] or "",
                }
                for r in rows
            ]

    def delete_live_drains_matching(self, tenant: str, vehicle_substr: str, start_prefix: str) -> int:
        """Remove a false-positive persisted live drain (e.g. prolonged tilt / sensor reboot snapback)."""
        with self._conn() as conn:
            cur = self._exec(
                conn,
                "DELETE FROM live_detected_drains WHERE tenant = ? AND UPPER(vehicle) LIKE ? AND start_time LIKE ?",
                (tenant.strip(), f"%{vehicle_substr.strip().upper()}%", f"{start_prefix.strip()}%"),
            )
            return int(getattr(cur, "rowcount", 0) or 0)

    def get_missing_location_coords(self, limit: int = 25) -> list[tuple[float, float]]:
        with self._conn() as conn:
            rows = self._fetchall(
                conn,
                """
                SELECT lat, lon FROM sessions WHERE lat IS NOT NULL AND lon IS NOT NULL AND (location_label IS NULL OR location_label = '')
                UNION
                SELECT lat, lon FROM audit_events WHERE lat IS NOT NULL AND lon IS NOT NULL AND (location_label IS NULL OR location_label = '')
                LIMIT ?
                """,
                (int(limit),),
            )
            seen: dict[str, tuple[float, float]] = {}
            for r in rows:
                lat, lon = float(r["lat"]), float(r["lon"])
                k = geo_grid_key(lat, lon)
                if k not in seen:
                    seen[k] = (lat, lon)
            return list(seen.values())

    def backfill_location_label(self, lat: float, lon: float, label: str) -> None:
        if not label:
            return
        with self._conn() as conn:
            for tbl in ("sessions", "audit_events"):
                self._exec(
                    conn,
                    f"""
                    UPDATE {tbl}
                    SET location_label = ?
                    WHERE lat IS NOT NULL AND lon IS NOT NULL
                      AND (location_label IS NULL OR location_label = '')
                      AND ABS(lat - ?) < 0.002 AND ABS(lon - ?) < 0.002
                    """,
                    (label[:160], float(lat), float(lon)),
                )

    def _seed_super_user(self) -> None:
        su_id = (os.getenv("CORTEX_SUPER_USER") or "super_user").strip()
        su_pass = (os.getenv("CORTEX_SUPER_PASS") or "A@super_user").strip()
        now = _now_ts()
        with self._conn() as conn:
            existing = self._fetchone(conn, "SELECT id, passcode_hash FROM users WHERE phone = ?", (su_id,))
            if not existing:
                self._exec(
                    conn,
                    """
                    INSERT INTO users (phone, full_name, passcode_hash, role, is_active, created_at, updated_at)
                    VALUES (?, ?, ?, 'SUPER_ADMIN', 1, ?, ?)
                    """,
                    (su_id, "Super Administrator", hash_secret(su_pass), now, now),
                )
            elif not verify_secret(su_pass, existing.get("passcode_hash") or ""):
                # Sync super_user password hash with configured default / env var without touching customers or users
                self._exec(
                    conn,
                    "UPDATE users SET passcode_hash = ?, updated_at = ? WHERE id = ?",
                    (hash_secret(su_pass), now, int(existing["id"])),
                )

    def storage_info(self) -> dict[str, Any]:
        return {
            "driver": "postgresql" if self.is_postgres else "sqlite",
            "persistentOnVercel": self.is_postgres,
        }

    # ------------------------------------------------------------------
    # Customer Management
    # ------------------------------------------------------------------
    def _customer_public(self, row: dict[str, Any], user_count: int = 0, active_sessions: int = 0) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "name": row["name"],
            "code": row["code"],
            "betaUsername": row["beta_username"],
            "hasBetaPassword": bool(row.get("beta_password_enc")),
            "dieselRateInr": float(row.get("diesel_rate_inr") or 98.38),
            "isActive": bool(row["is_active"]),
            "userCount": int(user_count),
            "activeSessions": int(active_sessions),
            "createdAtIst": _fmt_ist(row.get("created_at")),
            "updatedAtIst": _fmt_ist(row.get("updated_at")),
        }

    def list_customers(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = self._fetchall(conn, "SELECT * FROM customers ORDER BY name ASC")
            u_counts = {
                int(r["customer_id"]): int(r["cnt"])
                for r in self._fetchall(
                    conn, "SELECT customer_id, COUNT(*) AS cnt FROM user_customers GROUP BY customer_id"
                )
            }
            s_counts = {
                int(r["customer_id"]): int(r["cnt"])
                for r in self._fetchall(
                    conn,
                    "SELECT customer_id, COUNT(*) AS cnt FROM sessions WHERE status = 'ACTIVE' AND customer_id IS NOT NULL GROUP BY customer_id",
                )
            }
            return [
                self._customer_public(r, u_counts.get(int(r["id"]), 0), s_counts.get(int(r["id"]), 0))
                for r in rows
            ]

    def get_customer_internal(self, customer_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = self._fetchone(conn, "SELECT * FROM customers WHERE id = ?", (int(customer_id),))
            if not row:
                return None
            return {
                **row,
                "id": int(row["id"]),
                "isActive": bool(row["is_active"]),
                "betaPassword": decrypt_text(row.get("beta_password_enc") or ""),
            }

    def create_customer(
        self,
        *,
        name: str,
        code: str,
        beta_username: str,
        beta_password: str,
        diesel_rate_inr: float = 98.38,
    ) -> dict[str, Any]:
        clean_code = code.strip().upper()[:16]
        now = _now_ts()
        with self._conn() as conn:
            dup = self._fetchone(conn, "SELECT id FROM customers WHERE UPPER(code) = ?", (clean_code,))
            if dup:
                raise ValueError(f"Customer code '{clean_code}' already exists.")
            cid = self._insert_returning_id(
                conn,
                """
                INSERT INTO customers (name, code, beta_username, beta_password_enc, diesel_rate_inr, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (name.strip(), clean_code, beta_username.strip(), encrypt_text(beta_password), float(diesel_rate_inr), now, now),
            )
            row = self._fetchone(conn, "SELECT * FROM customers WHERE id = ?", (cid,))
            return self._customer_public(row)

    def update_customer(
        self,
        customer_id: int,
        *,
        name: str | None = None,
        code: str | None = None,
        beta_username: str | None = None,
        beta_password: str | None = None,
        diesel_rate_inr: float | None = None,
        is_active: bool | None = None,
    ) -> dict[str, Any] | None:
        now = _now_ts()
        with self._conn() as conn:
            row = self._fetchone(conn, "SELECT * FROM customers WHERE id = ?", (int(customer_id),))
            if not row:
                return None
            new_name = name.strip() if name is not None else row["name"]
            new_code = code.strip().upper()[:16] if code is not None else row["code"]
            if new_code != row["code"]:
                dup = self._fetchone(
                    conn, "SELECT id FROM customers WHERE UPPER(code) = ? AND id != ?", (new_code, int(customer_id))
                )
                if dup:
                    raise ValueError(f"Customer code '{new_code}' already exists.")
            new_bu = beta_username.strip() if beta_username is not None else row["beta_username"]
            new_bp = encrypt_text(beta_password) if (beta_password is not None and beta_password != "") else row["beta_password_enc"]
            new_rate = float(diesel_rate_inr) if diesel_rate_inr is not None else float(row.get("diesel_rate_inr") or 98.38)
            new_active = (1 if is_active else 0) if is_active is not None else int(row["is_active"])

            self._exec(
                conn,
                """
                UPDATE customers
                SET name = ?, code = ?, beta_username = ?, beta_password_enc = ?, diesel_rate_inr = ?, is_active = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_name, new_code, new_bu, new_bp, new_rate, new_active, now, int(customer_id)),
            )
            if is_active is False:
                self._revoke_customer_sessions_tx(conn, int(customer_id), "CUSTOMER_SUSPENDED", now)

            updated = self._fetchone(conn, "SELECT * FROM customers WHERE id = ?", (int(customer_id),))
            return self._customer_public(updated)

    def delete_customer(self, customer_id: int) -> bool:
        now = _now_ts()
        with self._conn() as conn:
            row = self._fetchone(conn, "SELECT id FROM customers WHERE id = ?", (int(customer_id),))
            if not row:
                return False
            self._revoke_customer_sessions_tx(conn, int(customer_id), "CUSTOMER_DELETED", now)
            self._exec(conn, "DELETE FROM customers WHERE id = ?", (int(customer_id),))
            return True

    def _revoke_customer_sessions_tx(self, conn: Any, customer_id: int, reason: str, now: float) -> int:
        active = self._fetchall(
            conn, "SELECT sid FROM sessions WHERE customer_id = ? AND status = 'ACTIVE'", (customer_id,)
        )
        for s in active:
            self._close_open_page_visits_tx(conn, s["sid"], now)
        self._exec(
            conn,
            "UPDATE sessions SET status = 'REVOKED', revoke_reason = ?, ended_at = ? WHERE customer_id = ? AND status = 'ACTIVE'",
            (reason, now, customer_id),
        )
        return len(active)

    # ------------------------------------------------------------------
    # User Management
    # ------------------------------------------------------------------
    def _assigned_customers_tx(self, conn: Any, user_id: int) -> list[dict[str, Any]]:
        rows = self._fetchall(
            conn,
            """
            SELECT c.id, c.name, c.code, c.beta_username, c.diesel_rate_inr, c.is_active
            FROM user_customers uc
            JOIN customers c ON c.id = uc.customer_id
            WHERE uc.user_id = ?
            ORDER BY c.name ASC
            """,
            (int(user_id),),
        )
        return [
            {
                "id": int(r["id"]),
                "name": r["name"],
                "code": r["code"],
                "betaUsername": r["beta_username"],
                "dieselRateInr": float(r.get("diesel_rate_inr") or 98.38),
                "isActive": bool(r["is_active"]),
            }
            for r in rows
        ]

    def list_users(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            users = self._fetchall(
                conn, "SELECT * FROM users WHERE role != 'SUPER_ADMIN' ORDER BY created_at DESC"
            )
            active_sess = {
                int(s["user_id"]): s
                for s in self._fetchall(
                    conn,
                    """
                    SELECT s.*, c.name AS customer_name, c.code AS customer_code
                    FROM sessions s
                    LEFT JOIN customers c ON c.id = s.customer_id
                    WHERE s.status = 'ACTIVE'
                    """,
                )
            }
            out = []
            for u in users:
                uid = int(u["id"])
                custs = self._assigned_customers_tx(conn, uid)
                sess = active_sess.get(uid)
                out.append({
                    "id": uid,
                    "phone": u["phone"],
                    "fullName": u["full_name"],
                    "role": u["role"],
                    "isActive": bool(u["is_active"]),
                    "customers": custs,
                    "customerIds": [c["id"] for c in custs],
                    "online": bool(sess),
                    "activeSession": {
                        "sid": sess["sid"],
                        "customerName": sess.get("customer_name"),
                        "customerCode": sess.get("customer_code"),
                        "loginAtIst": _fmt_ist(sess.get("login_at")),
                        "lastSeenAtIst": _fmt_ist(sess.get("last_seen_at")),
                        "ipAddress": sess.get("ip_address"),
                        "lat": sess.get("lat"),
                        "lon": sess.get("lon"),
                    } if sess else None,
                    "createdAtIst": _fmt_ist(u.get("created_at")),
                })
            return out

    def get_user_by_phone(self, raw_phone: str) -> dict[str, Any] | None:
        norm = normalize_phone(raw_phone)
        with self._conn() as conn:
            row = self._fetchone(conn, "SELECT * FROM users WHERE phone = ?", (norm,))
            if not row:
                return None
            uid = int(row["id"])
            row["id"] = uid
            row["isActive"] = bool(row["is_active"])
            row["customers"] = self._assigned_customers_tx(conn, uid)
            return row

    def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = self._fetchone(conn, "SELECT * FROM users WHERE id = ?", (int(user_id),))
            if not row:
                return None
            uid = int(row["id"])
            row["id"] = uid
            row["isActive"] = bool(row["is_active"])
            row["customers"] = self._assigned_customers_tx(conn, uid)
            return row

    def create_user(
        self,
        *,
        full_name: str,
        phone: str,
        customer_ids: list[int],
        passcode: str | None = None,
        role: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        norm_phone = normalize_phone(phone)
        if norm_phone == "super_user" or len(norm_phone) < 10:
            raise ValueError("Phone number must be at least 10 digits.")
        unique_cids = sorted({int(c) for c in (customer_ids or [])})
        if not unique_cids:
            raise ValueError("Assign at least one Customer to this user.")
        actual_pass = (passcode or "").strip() or default_passcode_from_phone(norm_phone)
        if len(actual_pass) < 4:
            raise ValueError("Passcode must be at least 4 characters.")
        actual_role = role or ("QA_MULTI" if len(unique_cids) > 1 else "STANDARD")
        if actual_role not in ("STANDARD", "QA_MULTI"):
            actual_role = "QA_MULTI" if len(unique_cids) > 1 else "STANDARD"
        now = _now_ts()

        with self._conn() as conn:
            dup = self._fetchone(conn, "SELECT id FROM users WHERE phone = ?", (norm_phone,))
            if dup:
                raise ValueError(f"Phone number '{norm_phone}' is already registered.")
            # Verify all customer IDs exist
            for cid in unique_cids:
                if not self._fetchone(conn, "SELECT id FROM customers WHERE id = ?", (cid,)):
                    raise ValueError(f"Customer ID {cid} does not exist.")
            uid = self._insert_returning_id(
                conn,
                """
                INSERT INTO users (phone, full_name, passcode_hash, role, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (norm_phone, full_name.strip(), hash_secret(actual_pass), actual_role, now, now),
            )
            for cid in unique_cids:
                self._exec(conn, "INSERT INTO user_customers (user_id, customer_id) VALUES (?, ?)", (uid, cid))
            custs = self._assigned_customers_tx(conn, uid)
            return (
                {
                    "id": uid,
                    "phone": norm_phone,
                    "fullName": full_name.strip(),
                    "role": actual_role,
                    "isActive": True,
                    "customers": custs,
                    "customerIds": [c["id"] for c in custs],
                    "online": False,
                    "activeSession": None,
                    "createdAtIst": _fmt_ist(now),
                },
                actual_pass,
            )

    def update_user(
        self,
        user_id: int,
        *,
        full_name: str | None = None,
        phone: str | None = None,
        customer_ids: list[int] | None = None,
        passcode: str | None = None,
        role: str | None = None,
        is_active: bool | None = None,
    ) -> dict[str, Any] | None:
        now = _now_ts()
        with self._conn() as conn:
            row = self._fetchone(conn, "SELECT * FROM users WHERE id = ?", (int(user_id),))
            if not row or row["role"] == "SUPER_ADMIN":
                return None

            new_name = full_name.strip() if full_name is not None else row["full_name"]
            new_phone = normalize_phone(phone) if phone is not None else row["phone"]
            if len(new_phone) < 10:
                raise ValueError("Phone number must be at least 10 digits.")
            if new_phone != row["phone"]:
                dup = self._fetchone(conn, "SELECT id FROM users WHERE phone = ? AND id != ?", (new_phone, int(user_id)))
                if dup:
                    raise ValueError(f"Phone number '{new_phone}' is already registered.")

            new_hash = hash_secret(passcode.strip()) if (passcode is not None and passcode.strip()) else row["passcode_hash"]
            new_active = (1 if is_active else 0) if is_active is not None else int(row["is_active"])

            if customer_ids is not None:
                unique_cids = sorted({int(c) for c in customer_ids})
                if not unique_cids:
                    raise ValueError("Assign at least one Customer to this user.")
                for cid in unique_cids:
                    if not self._fetchone(conn, "SELECT id FROM customers WHERE id = ?", (cid,)):
                        raise ValueError(f"Customer ID {cid} does not exist.")
                self._exec(conn, "DELETE FROM user_customers WHERE user_id = ?", (int(user_id),))
                for cid in unique_cids:
                    self._exec(conn, "INSERT INTO user_customers (user_id, customer_id) VALUES (?, ?)", (int(user_id), cid))
                new_role = role if role in ("STANDARD", "QA_MULTI") else ("QA_MULTI" if len(unique_cids) > 1 else "STANDARD")
            else:
                new_role = role if role in ("STANDARD", "QA_MULTI") else row["role"]

            self._exec(
                conn,
                """
                UPDATE users
                SET phone = ?, full_name = ?, passcode_hash = ?, role = ?, is_active = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_phone, new_name, new_hash, new_role, new_active, now, int(user_id)),
            )

            if is_active is False:
                self._revoke_user_sessions_tx(conn, int(user_id), "ACCOUNT_DISABLED", now)

            custs = self._assigned_customers_tx(conn, int(user_id))
            return {
                "id": int(user_id),
                "phone": new_phone,
                "fullName": new_name,
                "role": new_role,
                "isActive": bool(new_active),
                "customers": custs,
                "customerIds": [c["id"] for c in custs],
            }

    def reset_user_passcode_to_last4(self, user_id: int) -> tuple[bool, str]:
        now = _now_ts()
        with self._conn() as conn:
            row = self._fetchone(conn, "SELECT * FROM users WHERE id = ?", (int(user_id),))
            if not row or row["role"] == "SUPER_ADMIN":
                return False, ""
            new_pass = default_passcode_from_phone(row["phone"])
            self._exec(
                conn,
                "UPDATE users SET passcode_hash = ?, updated_at = ? WHERE id = ?",
                (hash_secret(new_pass), now, int(user_id)),
            )
            return True, new_pass

    def verify_user_passcode(self, user_row: dict[str, Any], passcode: str) -> bool:
        return verify_secret(passcode, user_row.get("passcode_hash") or "")

    # ------------------------------------------------------------------
    # Single-Session License Enforcement & Session Lifecycle
    # ------------------------------------------------------------------
    def _close_open_page_visits_tx(self, conn: Any, sid: str, now: float) -> None:
        open_rows = self._fetchall(
            conn, "SELECT id, entered_at, duration_sec FROM page_visits WHERE sid = ? AND exited_at IS NULL", (sid,)
        )
        for pv in open_rows:
            elapsed = max(float(pv.get("duration_sec") or 0.0), max(0.0, now - float(pv["entered_at"])))
            self._exec(
                conn,
                "UPDATE page_visits SET exited_at = ?, duration_sec = ? WHERE id = ?",
                (now, round(elapsed, 1), int(pv["id"])),
            )

    def _revoke_user_sessions_tx(
        self,
        conn: Any,
        user_id: int,
        reason: str,
        now: float,
        by_ip: str | None = None,
        by_lat: float | None = None,
        by_lon: float | None = None,
    ) -> list[dict[str, Any]]:
        active = self._fetchall(
            conn, "SELECT * FROM sessions WHERE user_id = ? AND status = 'ACTIVE'", (int(user_id),)
        )
        for s in active:
            self._close_open_page_visits_tx(conn, s["sid"], now)
        if active:
            self._exec(
                conn,
                """
                UPDATE sessions
                SET status = 'REVOKED', revoke_reason = ?, ended_at = ?,
                    revoked_by_ip = ?, revoked_by_lat = ?, revoked_by_lon = ?
                WHERE user_id = ? AND status = 'ACTIVE'
                """,
                (reason, now, by_ip, by_lat, by_lon, int(user_id)),
            )
        return active

    def create_session_evicting_prior(
        self,
        *,
        user_id: int,
        phone: str,
        full_name: str,
        customer_id: int | None,
        customer_name: str | None,
        beta_jwt: str | None,
        beta_jwt_exp: float | None,
        ip_address: str,
        user_agent: str,
        lat: float | None,
        lon: float | None,
        accuracy_m: float | None,
        location_label: str | None = None,
        evict_prior: bool = True,
    ) -> tuple[str, int]:
        now = _now_ts()
        sid = "s_" + secrets.token_urlsafe(18)
        loc_lbl = (location_label or "").strip()[:160] or None
        with self._conn() as conn:
            evicted = []
            if evict_prior:
                evicted = self._revoke_user_sessions_tx(
                    conn,
                    int(user_id),
                    "LICENSE_CONFLICT",
                    now,
                    by_ip=ip_address,
                    by_lat=lat,
                    by_lon=lon,
                )
                for old_s in evicted:
                    self._insert_audit_tx(
                        conn,
                        event_type="LICENSE_CONFLICT_EVICTED",
                        user_id=user_id,
                        phone=phone,
                        full_name=full_name,
                        customer_id=old_s.get("customer_id"),
                        customer_name=customer_name,
                        sid=old_s["sid"],
                        ip_address=ip_address,
                        user_agent=user_agent,
                        lat=lat,
                        lon=lon,
                        accuracy_m=accuracy_m,
                        location_label=loc_lbl,
                        meta={"evictedSid": old_s["sid"], "newSid": sid, "oldIp": old_s.get("ip_address")},
                        created_at=now,
                    )

            self._exec(
                conn,
                """
                INSERT INTO sessions (
                    sid, user_id, customer_id, status, beta_jwt, beta_jwt_exp,
                    login_at, last_seen_at, ip_address, user_agent, lat, lon, accuracy_m, location_label
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    int(user_id),
                    int(customer_id) if customer_id is not None else None,
                    beta_jwt,
                    beta_jwt_exp,
                    now,
                    now,
                    ip_address,
                    user_agent[:300],
                    lat,
                    lon,
                    accuracy_m,
                    loc_lbl,
                ),
            )
            self._insert_audit_tx(
                conn,
                event_type="LOGIN_SUCCESS",
                user_id=user_id,
                phone=phone,
                full_name=full_name,
                customer_id=customer_id,
                customer_name=customer_name,
                sid=sid,
                ip_address=ip_address,
                user_agent=user_agent,
                lat=lat,
                lon=lon,
                accuracy_m=accuracy_m,
                location_label=loc_lbl,
                meta={"evictedPriorCount": len(evicted)},
                created_at=now,
            )
        return sid, len(evicted)

    def get_session(self, sid: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = self._fetchone(
                conn,
                """
                SELECT s.*, u.phone, u.full_name, u.role, u.is_active AS user_active,
                       c.name AS customer_name, c.code AS customer_code, c.beta_username,
                       c.diesel_rate_inr, c.is_active AS customer_active
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                LEFT JOIN customers c ON c.id = s.customer_id
                WHERE s.sid = ?
                """,
                (sid,),
            )
            return row

    def update_session_beta_token(self, sid: str, beta_jwt: str, beta_jwt_exp: float) -> None:
        with self._conn() as conn:
            self._exec(
                conn,
                "UPDATE sessions SET beta_jwt = ?, beta_jwt_exp = ? WHERE sid = ?",
                (beta_jwt, beta_jwt_exp, sid),
            )

    def logout_session(self, sid: str, ip_address: str = "", user_agent: str = "") -> bool:
        now = _now_ts()
        with self._conn() as conn:
            s = self._fetchone(
                conn,
                """
                SELECT s.*, u.phone, u.full_name, c.name AS customer_name
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                LEFT JOIN customers c ON c.id = s.customer_id
                WHERE s.sid = ?
                """,
                (sid,),
            )
            if not s:
                return False
            self._close_open_page_visits_tx(conn, sid, now)
            if s["status"] == "ACTIVE":
                self._exec(
                    conn,
                    "UPDATE sessions SET status = 'LOGGED_OUT', ended_at = ? WHERE sid = ?",
                    (now, sid),
                )
                self._insert_audit_tx(
                    conn,
                    event_type="LOGOUT",
                    user_id=s["user_id"],
                    phone=s["phone"],
                    full_name=s["full_name"],
                    customer_id=s.get("customer_id"),
                    customer_name=s.get("customer_name"),
                    sid=sid,
                    ip_address=ip_address or s.get("ip_address") or "",
                    user_agent=user_agent or s.get("user_agent") or "",
                    lat=s.get("lat"),
                    lon=s.get("lon"),
                    accuracy_m=s.get("accuracy_m"),
                    meta={"durationSec": round(max(0.0, now - float(s["login_at"])), 1)},
                    created_at=now,
                )
            return True

    def force_logout_user(self, user_id: int, admin_name: str = "super_user") -> int:
        now = _now_ts()
        with self._conn() as conn:
            u = self._fetchone(conn, "SELECT * FROM users WHERE id = ?", (int(user_id),))
            if not u:
                return 0
            evicted = self._revoke_user_sessions_tx(conn, int(user_id), "ADMIN_FORCE_LOGOUT", now)
            for old_s in evicted:
                self._insert_audit_tx(
                    conn,
                    event_type="ADMIN_FORCE_LOGOUT",
                    user_id=int(user_id),
                    phone=u["phone"],
                    full_name=u["full_name"],
                    customer_id=old_s.get("customer_id"),
                    customer_name=None,
                    sid=old_s["sid"],
                    ip_address=old_s.get("ip_address") or "",
                    user_agent=old_s.get("user_agent") or "",
                    lat=old_s.get("lat"),
                    lon=old_s.get("lon"),
                    accuracy_m=old_s.get("accuracy_m"),
                    meta={"forcedBy": admin_name},
                    created_at=now,
                )
            return len(evicted)

    # ------------------------------------------------------------------
    # Page Navigation, Heartbeat & Dwell-Time Tracking
    # ------------------------------------------------------------------
    def record_page_enter(
        self,
        *,
        sid: str,
        user_id: int,
        customer_id: int | None,
        page: str,
        context: str = "",
    ) -> int:
        now = _now_ts()
        clean_page = (page or "overview").strip()[:48]
        clean_ctx = (context or "").strip()[:180]
        with self._conn() as conn:
            self._close_open_page_visits_tx(conn, sid, now)
            self._exec(conn, "UPDATE sessions SET last_seen_at = ? WHERE sid = ?", (now, sid))
            return self._insert_returning_id(
                conn,
                """
                INSERT INTO page_visits (sid, user_id, customer_id, page, context, entered_at, duration_sec)
                VALUES (?, ?, ?, ?, ?, ?, 0.0)
                """,
                (sid, int(user_id), int(customer_id) if customer_id is not None else None, clean_page, clean_ctx, now),
            )

    def record_heartbeat(
        self,
        *,
        sid: str,
        user_id: int,
        customer_id: int | None,
        page: str,
        active_delta_sec: float = 15.0,
        context: str = "",
    ) -> None:
        now = _now_ts()
        delta = max(0.0, min(120.0, float(active_delta_sec or 0.0)))
        clean_page = (page or "overview").strip()[:48]
        with self._conn() as conn:
            self._exec(conn, "UPDATE sessions SET last_seen_at = ? WHERE sid = ?", (now, sid))
            open_pv = self._fetchone(
                conn,
                "SELECT id, page, duration_sec FROM page_visits WHERE sid = ? AND exited_at IS NULL ORDER BY id DESC LIMIT 1",
                (sid,),
            )
            if open_pv and open_pv["page"] == clean_page:
                new_dur = round(float(open_pv["duration_sec"] or 0.0) + delta, 1)
                self._exec(
                    conn,
                    "UPDATE page_visits SET duration_sec = ?, context = COALESCE(NULLIF(?, ''), context) WHERE id = ?",
                    (new_dur, (context or "").strip()[:180], int(open_pv["id"])),
                )
            else:
                self._close_open_page_visits_tx(conn, sid, now)
                self._exec(
                    conn,
                    """
                    INSERT INTO page_visits (sid, user_id, customer_id, page, context, entered_at, duration_sec)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid,
                        int(user_id),
                        int(customer_id) if customer_id is not None else None,
                        clean_page,
                        (context or "").strip()[:180],
                        now,
                        round(delta, 1),
                    ),
                )

    def record_page_exit(self, *, sid: str, active_delta_sec: float = 0.0) -> None:
        now = _now_ts()
        delta = max(0.0, min(120.0, float(active_delta_sec or 0.0)))
        with self._conn() as conn:
            open_rows = self._fetchall(
                conn, "SELECT id, duration_sec FROM page_visits WHERE sid = ? AND exited_at IS NULL", (sid,)
            )
            for pv in open_rows:
                new_dur = round(float(pv.get("duration_sec") or 0.0) + delta, 1)
                self._exec(
                    conn,
                    "UPDATE page_visits SET exited_at = ?, duration_sec = ? WHERE id = ?",
                    (now, new_dur, int(pv["id"])),
                )
            self._exec(conn, "UPDATE sessions SET last_seen_at = ? WHERE sid = ?", (now, sid))

    # ------------------------------------------------------------------
    # Audit Logging & Admin Activity Queries
    # ------------------------------------------------------------------
    def _insert_audit_tx(
        self,
        conn: Any,
        *,
        event_type: str,
        user_id: int | None,
        phone: str | None,
        full_name: str | None,
        customer_id: int | None,
        customer_name: str | None,
        sid: str | None,
        ip_address: str | None,
        user_agent: str | None,
        lat: float | None,
        lon: float | None,
        accuracy_m: float | None,
        location_label: str | None = None,
        meta: dict[str, Any] | None = None,
        created_at: float | None = None,
    ) -> None:
        self._exec(
            conn,
            """
            INSERT INTO audit_events (
                event_type, user_id, phone, full_name, customer_id, customer_name,
                sid, ip_address, user_agent, lat, lon, accuracy_m, location_label, meta_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                user_id,
                phone,
                full_name,
                customer_id,
                customer_name,
                sid,
                (ip_address or "")[:80],
                (user_agent or "")[:300],
                lat,
                lon,
                accuracy_m,
                (location_label or "").strip()[:160] or None,
                json.dumps(meta or {}),
                created_at or _now_ts(),
            ),
        )

    def log_audit_event(self, **kwargs: Any) -> None:
        with self._conn() as conn:
            self._insert_audit_tx(conn, **kwargs)

    def get_active_sessions(self) -> list[dict[str, Any]]:
        now = _now_ts()
        with self._conn() as conn:
            rows = self._fetchall(
                conn,
                """
                SELECT s.*, u.phone, u.full_name, u.role,
                       c.name AS customer_name, c.code AS customer_code
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                LEFT JOIN customers c ON c.id = s.customer_id
                WHERE s.status = 'ACTIVE' AND u.role != 'SUPER_ADMIN'
                ORDER BY s.last_seen_at DESC
                """,
            )
            out = []
            for r in rows:
                pv = self._fetchone(
                    conn,
                    "SELECT page, context, duration_sec FROM page_visits WHERE sid = ? ORDER BY id DESC LIMIT 1",
                    (r["sid"],),
                )
                out.append({
                    "sid": r["sid"],
                    "userId": int(r["user_id"]),
                    "phone": r["phone"],
                    "fullName": r["full_name"],
                    "role": r["role"],
                    "customerId": int(r["customer_id"]) if r.get("customer_id") is not None else None,
                    "customerName": r.get("customer_name") or "—",
                    "customerCode": r.get("customer_code") or "—",
                    "loginAtIst": _fmt_ist(r["login_at"]),
                    "lastSeenAtIst": _fmt_ist(r["last_seen_at"]),
                    "sessionDurationSec": round(max(0.0, now - float(r["login_at"])), 1),
                    "idleSec": round(max(0.0, now - float(r["last_seen_at"])), 1),
                    "ipAddress": r.get("ip_address") or "",
                    "userAgent": r.get("user_agent") or "",
                    "device": parse_user_agent(r.get("user_agent")),
                    "lat": r.get("lat"),
                    "lon": r.get("lon"),
                    "accuracyM": r.get("accuracy_m"),
                    "locationLabel": r.get("location_label") or "",
                    "currentPage": pv["page"] if pv else "overview",
                    "currentContext": pv.get("context") if pv else "",
                })
            return out

    def get_audit_events(
        self,
        *,
        limit: int = 200,
        user_id: int | None = None,
        customer_id: int | None = None,
        event_type: str | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(int(user_id))
        if customer_id is not None:
            clauses.append("customer_id = ?")
            params.append(int(customer_id))
        if event_type and event_type != "ALL":
            clauses.append("event_type = ?")
            params.append(event_type)
        if search:
            q = f"%{search.strip().lower()}%"
            clauses.append("(LOWER(COALESCE(phone,'')) LIKE ? OR LOWER(COALESCE(full_name,'')) LIKE ? OR LOWER(COALESCE(customer_name,'')) LIKE ?)")
            params.extend([q, q, q])
        params.append(max(1, min(1000, int(limit))))

        with self._conn() as conn:
            rows = self._fetchall(
                conn,
                f"SELECT * FROM audit_events WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            )
            out = []
            for r in rows:
                try:
                    meta = json.loads(r.get("meta_json") or "{}")
                except Exception:
                    meta = {}
                out.append({
                    "id": int(r["id"]),
                    "eventType": r["event_type"],
                    "userId": r.get("user_id"),
                    "phone": r.get("phone") or "",
                    "fullName": r.get("full_name") or "",
                    "customerId": r.get("customer_id"),
                    "customerName": r.get("customer_name") or "",
                    "sid": r.get("sid") or "",
                    "ipAddress": r.get("ip_address") or "",
                    "userAgent": r.get("user_agent") or "",
                    "device": parse_user_agent(r.get("user_agent")),
                    "lat": r.get("lat"),
                    "lon": r.get("lon"),
                    "accuracyM": r.get("accuracy_m"),
                    "locationLabel": r.get("location_label") or "",
                    "meta": meta,
                    "createdAtIst": _fmt_ist(r["created_at"]),
                })
            return out

    def get_page_dwell_analytics(
        self,
        *,
        user_id: int | None = None,
        customer_id: int | None = None,
        limit_visits: int = 200,
    ) -> dict[str, Any]:
        clauses = ["u.role != 'SUPER_ADMIN'"]
        params: list[Any] = []
        if user_id is not None:
            clauses.append("pv.user_id = ?")
            params.append(int(user_id))
        if customer_id is not None:
            clauses.append("pv.customer_id = ?")
            params.append(int(customer_id))
        where_sql = " AND ".join(clauses)

        with self._conn() as conn:
            by_page = self._fetchall(
                conn,
                f"""
                SELECT pv.page, COUNT(*) AS visits, SUM(pv.duration_sec) AS total_sec,
                       COUNT(DISTINCT pv.user_id) AS unique_users
                FROM page_visits pv
                JOIN users u ON u.id = pv.user_id
                WHERE {where_sql}
                GROUP BY pv.page
                ORDER BY total_sec DESC
                """,
                tuple(params),
            )
            by_user = self._fetchall(
                conn,
                f"""
                SELECT u.id AS user_id, u.phone, u.full_name,
                       COUNT(*) AS visits, SUM(pv.duration_sec) AS total_sec,
                       MAX(pv.entered_at) AS last_visit_at
                FROM page_visits pv
                JOIN users u ON u.id = pv.user_id
                WHERE {where_sql}
                GROUP BY u.id, u.phone, u.full_name
                ORDER BY total_sec DESC
                """,
                tuple(params),
            )
            recent = self._fetchall(
                conn,
                f"""
                SELECT pv.*, u.phone, u.full_name, c.name AS customer_name, c.code AS customer_code,
                       s.lat, s.lon, s.ip_address, s.location_label, s.user_agent
                FROM page_visits pv
                JOIN users u ON u.id = pv.user_id
                LEFT JOIN customers c ON c.id = pv.customer_id
                LEFT JOIN sessions s ON s.sid = pv.sid
                WHERE {where_sql}
                ORDER BY pv.entered_at DESC
                LIMIT ?
                """,
                tuple(params + [max(1, min(500, int(limit_visits)))]),
            )
            return {
                "byPage": [
                    {
                        "page": r["page"],
                        "visits": int(r["visits"]),
                        "totalSec": round(float(r["total_sec"] or 0.0), 1),
                        "uniqueUsers": int(r["unique_users"]),
                    }
                    for r in by_page
                ],
                "byUser": [
                    {
                        "userId": int(r["user_id"]),
                        "phone": r["phone"],
                        "fullName": r["full_name"],
                        "visits": int(r["visits"]),
                        "totalSec": round(float(r["total_sec"] or 0.0), 1),
                        "lastVisitAtIst": _fmt_ist(r.get("last_visit_at")),
                    }
                    for r in by_user
                ],
                "recentVisits": [
                    {
                        "id": int(r["id"]),
                        "sid": r["sid"],
                        "userId": int(r["user_id"]),
                        "phone": r["phone"],
                        "fullName": r["full_name"],
                        "customerName": r.get("customer_name") or "—",
                        "customerCode": r.get("customer_code") or "—",
                        "page": r["page"],
                        "context": r.get("context") or "",
                        "enteredAtIst": _fmt_ist(r["entered_at"]),
                        "exitedAtIst": _fmt_ist(r.get("exited_at")),
                        "durationSec": round(float(r.get("duration_sec") or 0.0), 1),
                        "lat": r.get("lat"),
                        "lon": r.get("lon"),
                        "locationLabel": r.get("location_label") or "",
                        "device": parse_user_agent(r.get("user_agent")),
                        "ipAddress": r.get("ip_address") or "",
                    }
                    for r in recent
                ],
            }

    # ------------------------------------------------------------------
    # Scalable 20+ User Activity Summary & Per-User Deep-Dive History
    # ------------------------------------------------------------------
    def get_users_activity_summary(
        self,
        *,
        days: int = 30,
        customer_id: int | None = None,
        status: str = "ALL",
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        now = _now_ts()
        cutoff = (now - days * 86400.0) if days and days > 0 else 0.0
        with self._conn() as conn:
            users = self._fetchall(conn, "SELECT * FROM users WHERE role != 'SUPER_ADMIN' ORDER BY full_name ASC")
            all_cust_map: dict[int, list[dict[str, Any]]] = {}
            for r in self._fetchall(
                conn,
                """
                SELECT uc.user_id, c.id, c.name, c.code
                FROM user_customers uc JOIN customers c ON c.id = uc.customer_id
                ORDER BY c.name ASC
                """,
            ):
                all_cust_map.setdefault(int(r["user_id"]), []).append(
                    {"id": int(r["id"]), "name": r["name"], "code": r["code"]}
                )

            sess_rows = self._fetchall(
                conn,
                """
                SELECT s.*, c.name AS customer_name, c.code AS customer_code
                FROM sessions s
                LEFT JOIN customers c ON c.id = s.customer_id
                WHERE s.login_at >= ?
                ORDER BY s.login_at DESC
                """,
                (cutoff,),
            )
            sess_by_user: dict[int, list[dict[str, Any]]] = {}
            for s in sess_rows:
                sess_by_user.setdefault(int(s["user_id"]), []).append(s)

            pv_rows = self._fetchall(
                conn,
                """
                SELECT user_id, page, COUNT(*) AS visits, SUM(duration_sec) AS total_sec
                FROM page_visits
                WHERE entered_at >= ?
                GROUP BY user_id, page
                """,
                (cutoff,),
            )
            pv_by_user: dict[int, dict[str, dict[str, Any]]] = {}
            for p in pv_rows:
                uid = int(p["user_id"])
                pv_by_user.setdefault(uid, {})[str(p["page"])] = {
                    "visits": int(p["visits"]),
                    "sec": round(float(p["total_sec"] or 0.0), 1),
                }

            audit_rows = self._fetchall(
                conn,
                """
                SELECT user_id, event_type, COUNT(*) AS cnt
                FROM audit_events
                WHERE created_at >= ? AND user_id IS NOT NULL
                GROUP BY user_id, event_type
                """,
                (cutoff,),
            )
            audit_by_user: dict[int, dict[str, int]] = {}
            for a in audit_rows:
                audit_by_user.setdefault(int(a["user_id"]), {})[str(a["event_type"])] = int(a["cnt"])

            # Latest current page for online sessions
            active_page_by_sid: dict[str, str] = {}
            for s in sess_rows:
                if s["status"] == "ACTIVE":
                    lpv = self._fetchone(
                        conn, "SELECT page FROM page_visits WHERE sid = ? ORDER BY id DESC LIMIT 1", (s["sid"],)
                    )
                    if lpv:
                        active_page_by_sid[s["sid"]] = str(lpv["page"])

            out: list[dict[str, Any]] = []
            q = (search or "").strip().lower()
            for u in users:
                uid = int(u["id"])
                custs = all_cust_map.get(uid, [])
                if customer_id is not None and not any(c["id"] == int(customer_id) for c in custs):
                    continue

                u_sess = sess_by_user.get(uid, [])
                active_s = next((s for s in u_sess if s["status"] == "ACTIVE"), None)
                last_s = u_sess[0] if u_sess else None

                pages_map = pv_by_user.get(uid, {})
                total_sec = round(sum(v["sec"] for v in pages_map.values()), 1)
                total_visits = sum(v["visits"] for v in pages_map.values())
                top_page = None
                top_page_pct = 0
                if pages_map and total_sec > 0:
                    tp = max(pages_map.items(), key=lambda kv: kv[1]["sec"])
                    top_page = tp[0]
                    top_page_pct = round((tp[1]["sec"] / total_sec) * 100)

                aud = audit_by_user.get(uid, {})
                lic_kicks = aud.get("LICENSE_CONFLICT_EVICTED", 0)
                geo_den = aud.get("GEO_DENIED", 0)

                if status == "ONLINE" and not active_s:
                    continue
                if status == "ACTIVE" and not u_sess:
                    continue
                if status == "ALERTS" and (lic_kicks + geo_den) == 0:
                    continue

                last_loc = (last_s.get("location_label") or "") if last_s else ""
                if q:
                    hay = f"{u['full_name']} {u['phone']} {last_loc} {' '.join(c['name'] + ' ' + c['code'] for c in custs)}".lower()
                    if q not in hay:
                        continue

                out.append({
                    "userId": uid,
                    "fullName": u["full_name"],
                    "phone": u["phone"],
                    "role": u["role"],
                    "isActive": bool(u["is_active"]),
                    "customers": custs,
                    "online": bool(active_s),
                    "currentPage": active_page_by_sid.get(active_s["sid"], "overview") if active_s else None,
                    "currentCustomer": active_s.get("customer_name") if active_s else None,
                    "lastLoginAt": float(last_s["login_at"]) if last_s else 0.0,
                    "lastLoginAtIst": _fmt_ist(last_s["login_at"]) if last_s else None,
                    "lastSeenAtIst": _fmt_ist(last_s["last_seen_at"]) if last_s else None,
                    "lastLocation": last_loc,
                    "lastLat": last_s.get("lat") if last_s else None,
                    "lastLon": last_s.get("lon") if last_s else None,
                    "lastIp": last_s.get("ip_address") if last_s else "",
                    "lastDevice": parse_user_agent(last_s.get("user_agent")) if last_s else "",
                    "totalLogins": len(u_sess),
                    "totalTimeSec": total_sec,
                    "totalVisits": total_visits,
                    "pageBreakdown": {k: v["sec"] for k, v in pages_map.items()},
                    "topPage": top_page,
                    "topPagePct": top_page_pct,
                    "licenseConflicts": lic_kicks,
                    "geoDenials": geo_den,
                })
            return out

    def get_user_activity_detail(self, user_id: int, *, days: int = 30) -> dict[str, Any] | None:
        now = _now_ts()
        cutoff = (now - days * 86400.0) if days and days > 0 else 0.0
        with self._conn() as conn:
            u = self._fetchone(conn, "SELECT * FROM users WHERE id = ?", (int(user_id),))
            if not u:
                return None
            custs = self._assigned_customers_tx(conn, int(user_id))

            sess_rows = self._fetchall(
                conn,
                """
                SELECT s.*, c.name AS customer_name, c.code AS customer_code
                FROM sessions s
                LEFT JOIN customers c ON c.id = s.customer_id
                WHERE s.user_id = ? AND s.login_at >= ?
                ORDER BY s.login_at DESC
                LIMIT 100
                """,
                (int(user_id), cutoff),
            )
            pv_rows = self._fetchall(
                conn,
                """
                SELECT pv.*, c.name AS customer_name
                FROM page_visits pv
                LEFT JOIN customers c ON c.id = pv.customer_id
                WHERE pv.user_id = ? AND pv.entered_at >= ?
                ORDER BY pv.entered_at ASC
                """,
                (int(user_id), cutoff),
            )
            aud_rows = self._fetchall(
                conn,
                """
                SELECT * FROM audit_events
                WHERE user_id = ? AND created_at >= ?
                ORDER BY created_at DESC
                LIMIT 150
                """,
                (int(user_id), cutoff),
            )

            # Group page visits by session & aggregate by page
            pv_by_sid: dict[str, list[dict[str, Any]]] = {}
            page_agg: dict[str, dict[str, Any]] = {}
            total_time_sec = 0.0
            for pv in pv_rows:
                dur = round(float(pv.get("duration_sec") or 0.0), 1)
                total_time_sec += dur
                pg = str(pv["page"])
                pa = page_agg.setdefault(pg, {"page": pg, "visits": 0, "totalSec": 0.0})
                pa["visits"] += 1
                pa["totalSec"] = round(pa["totalSec"] + dur, 1)
                pv_by_sid.setdefault(pv["sid"], []).append({
                    "page": pg,
                    "context": pv.get("context") or "",
                    "enteredAtIst": _fmt_ist(pv["entered_at"]),
                    "exitedAtIst": _fmt_ist(pv.get("exited_at")),
                    "durationSec": dur,
                    "isLive": pv.get("exited_at") is None,
                })

            by_page = sorted(page_agg.values(), key=lambda x: x["totalSec"], reverse=True)
            for p in by_page:
                p["sharePct"] = round((p["totalSec"] / max(total_time_sec, 1.0)) * 100.0, 1)
                p["avgSec"] = round(p["totalSec"] / max(1, p["visits"]), 1)

            # Distinct login locations summary
            loc_agg: dict[str, dict[str, Any]] = {}
            sessions_out = []
            for s in sess_rows:
                end_ts = float(s["ended_at"]) if s.get("ended_at") else now
                dur_s = round(max(0.0, end_ts - float(s["login_at"])), 1)
                loc_lbl = (s.get("location_label") or "").strip()
                lat, lon = s.get("lat"), s.get("lon")
                if lat is not None and lon is not None:
                    lkey = loc_lbl.lower() if loc_lbl else geo_grid_key(lat, lon)
                    la = loc_agg.setdefault(lkey, {
                        "locationLabel": loc_lbl or f"{lat:.4f}, {lon:.4f}",
                        "lat": lat,
                        "lon": lon,
                        "count": 0,
                        "lastSeenAtIst": _fmt_ist(s["login_at"]),
                        "devices": set(),
                    })
                    la["count"] += 1
                    la["devices"].add(parse_user_agent(s.get("user_agent")))

                sessions_out.append({
                    "sid": s["sid"],
                    "status": s["status"],
                    "revokeReason": s.get("revoke_reason") or "",
                    "customerName": s.get("customer_name") or "—",
                    "customerCode": s.get("customer_code") or "—",
                    "loginAtIst": _fmt_ist(s["login_at"]),
                    "lastSeenAtIst": _fmt_ist(s["last_seen_at"]),
                    "endedAtIst": _fmt_ist(s.get("ended_at")),
                    "durationSec": dur_s,
                    "ipAddress": s.get("ip_address") or "",
                    "device": parse_user_agent(s.get("user_agent")),
                    "lat": lat,
                    "lon": lon,
                    "accuracyM": s.get("accuracy_m"),
                    "locationLabel": loc_lbl,
                    "pageTrail": pv_by_sid.get(s["sid"], []),
                })

            locations_out = sorted(
                [
                    {
                        "locationLabel": v["locationLabel"],
                        "lat": v["lat"],
                        "lon": v["lon"],
                        "loginCount": v["count"],
                        "lastSeenAtIst": v["lastSeenAtIst"],
                        "devices": sorted(v["devices"]),
                    }
                    for v in loc_agg.values()
                ],
                key=lambda x: x["loginCount"],
                reverse=True,
            )

            audits_out = []
            for a in aud_rows:
                try:
                    meta = json.loads(a.get("meta_json") or "{}")
                except Exception:
                    meta = {}
                audits_out.append({
                    "id": int(a["id"]),
                    "eventType": a["event_type"],
                    "customerName": a.get("customer_name") or "",
                    "ipAddress": a.get("ip_address") or "",
                    "device": parse_user_agent(a.get("user_agent")),
                    "lat": a.get("lat"),
                    "lon": a.get("lon"),
                    "accuracyM": a.get("accuracy_m"),
                    "locationLabel": a.get("location_label") or "",
                    "meta": meta,
                    "createdAtIst": _fmt_ist(a["created_at"]),
                })

            active_s = next((s for s in sessions_out if s["status"] == "ACTIVE"), None)
            return {
                "user": {
                    "id": int(u["id"]),
                    "fullName": u["full_name"],
                    "phone": u["phone"],
                    "role": u["role"],
                    "isActive": bool(u["is_active"]),
                    "customers": custs,
                    "online": bool(active_s),
                    "activeSession": active_s,
                },
                "kpis": {
                    "totalSessions": len(sessions_out),
                    "totalTimeSec": round(total_time_sec, 1),
                    "avgSessionSec": round(total_time_sec / max(1, len(sessions_out)), 1),
                    "totalPageVisits": len(pv_rows),
                    "uniqueLocations": len(locations_out),
                    "licenseConflicts": sum(1 for a in audits_out if a["eventType"] == "LICENSE_CONFLICT_EVICTED"),
                    "geoDenials": sum(1 for a in audits_out if a["eventType"] == "GEO_DENIED"),
                },
                "byPage": by_page,
                "locations": locations_out,
                "sessions": sessions_out,
                "auditEvents": audits_out,
            }

    # ==================== MACHINE HMR BASELINES & DAILY LIVE-FUEL HMR CACHE ====================

    def list_hmr_baselines(self, tenant: str) -> dict[int, dict[str, Any]]:
        t = (tenant or "default").strip()
        with self._conn() as conn:
            rows = self._fetchall(
                conn,
                """
                SELECT asset_id, asset_name, base_hmr, base_date, notes, updated_by, updated_at
                FROM asset_hmr_baselines
                WHERE tenant = ?
                """,
                (t,),
            )
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            aid = int(r["asset_id"])
            out[aid] = {
                "assetId": aid,
                "assetName": str(r["asset_name"]),
                "baseHmr": round(float(r["base_hmr"]), 2),
                "baseDate": str(r["base_date"])[:10],
                "notes": str(r.get("notes") or ""),
                "updatedBy": str(r.get("updated_by") or ""),
                "updatedAtIst": _fmt_ist(r.get("updated_at")),
            }
        return out

    def upsert_hmr_baseline(
        self,
        *,
        tenant: str,
        asset_id: int,
        asset_name: str,
        base_hmr: float,
        base_date: str,
        notes: str = "",
        updated_by: str = "",
    ) -> dict[str, Any]:
        t = (tenant or "default").strip()
        now = _now_ts()
        with self._conn() as conn:
            if self.is_postgres:
                self._exec(
                    conn,
                    """
                    INSERT INTO asset_hmr_baselines
                        (tenant, asset_id, asset_name, base_hmr, base_date, notes, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (tenant, asset_id) DO UPDATE SET
                        asset_name = EXCLUDED.asset_name,
                        base_hmr = EXCLUDED.base_hmr,
                        base_date = EXCLUDED.base_date,
                        notes = EXCLUDED.notes,
                        updated_by = EXCLUDED.updated_by,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (t, int(asset_id), asset_name.strip(), float(base_hmr), base_date[:10], notes.strip(), updated_by.strip(), now),
                )
            else:
                self._exec(
                    conn,
                    """
                    INSERT OR REPLACE INTO asset_hmr_baselines
                        (tenant, asset_id, asset_name, base_hmr, base_date, notes, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (t, int(asset_id), asset_name.strip(), float(base_hmr), base_date[:10], notes.strip(), updated_by.strip(), now),
                )
        return {
            "assetId": int(asset_id),
            "assetName": asset_name.strip(),
            "baseHmr": round(float(base_hmr), 2),
            "baseDate": base_date[:10],
            "notes": notes.strip(),
            "updatedBy": updated_by.strip(),
            "updatedAtIst": _fmt_ist(now),
        }

    def save_daily_fuel_hmr_batch(self, tenant: str, entries: list[tuple[int, str, float]]) -> None:
        if not entries:
            return
        t = (tenant or "default").strip()
        now = _now_ts()
        with self._conn() as conn:
            for aid, d_iso, hrs in entries:
                if self.is_postgres:
                    self._exec(
                        conn,
                        """
                        INSERT INTO asset_daily_fuel_hmr (tenant, asset_id, date_iso, fuel_hmr_hrs, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT (tenant, asset_id, date_iso) DO UPDATE SET
                            fuel_hmr_hrs = GREATEST(asset_daily_fuel_hmr.fuel_hmr_hrs, EXCLUDED.fuel_hmr_hrs),
                            updated_at = EXCLUDED.updated_at
                        """,
                        (t, int(aid), str(d_iso)[:10], float(hrs), now),
                    )
                else:
                    self._exec(
                        conn,
                        """
                        INSERT INTO asset_daily_fuel_hmr (tenant, asset_id, date_iso, fuel_hmr_hrs, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(tenant, asset_id, date_iso) DO UPDATE SET
                            fuel_hmr_hrs = MAX(asset_daily_fuel_hmr.fuel_hmr_hrs, excluded.fuel_hmr_hrs),
                            updated_at = excluded.updated_at
                        """,
                        (t, int(aid), str(d_iso)[:10], float(hrs), now),
                    )

    def list_daily_fuel_hmr(self, tenant: str) -> dict[int, dict[str, float]]:
        t = (tenant or "default").strip()
        with self._conn() as conn:
            rows = self._fetchall(
                conn,
                "SELECT asset_id, date_iso, fuel_hmr_hrs FROM asset_daily_fuel_hmr WHERE tenant = ?",
                (t,),
            )
        out: dict[int, dict[str, float]] = {}
        for r in rows:
            aid = int(r["asset_id"])
            out.setdefault(aid, {})[str(r["date_iso"])[:10]] = round(float(r["fuel_hmr_hrs"] or 0.0), 2)
        return out
