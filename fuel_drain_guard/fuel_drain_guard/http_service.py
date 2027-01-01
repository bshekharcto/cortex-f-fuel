"""Zero-dependency HTTP microservice / webhook sidecar so ANY stack (Java, Node, Go, PHP, AWS) can plug in."""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .adapters import from_cognecto_event, parse_hardware_capability, parse_packets, parse_timestamp
from .engine import DrainGuardEngine
from .storage import SQLiteStore, serialize_tracked_alert


def make_handler(engine: DrainGuardEngine):
    class DrainGuardHTTPHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, body: Any) -> None:
            raw = json.dumps(body, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep stdout clean for sidecar containers / tests

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "fuel-drain-guard",
                        "tracked_alerts": len(engine.list_alerts()),
                        "active_customer_alerts": len(engine.active_customer_alerts()),
                        "nullified_alerts": len(engine.nullified_alerts()),
                    },
                )
                return
            if self.path.rstrip("/") == "/v1/alerts":
                self._send_json(
                    HTTPStatus.OK,
                    {"alerts": [serialize_tracked_alert(a) for a in engine.list_alerts()]},
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {self.path}"})

        def do_POST(self) -> None:  # noqa: N802
            try:
                body = self._read_json()
                path = self.path.rstrip("/")

                if path == "/v1/alerts/intercept":
                    raw_alert = body["alert"]
                    cand = from_cognecto_event(
                        raw_alert,
                        asset_id=str(raw_alert["asset_id"]),
                        asset_class=str(raw_alert.get("asset_class") or "excavator"),
                        alert_id=raw_alert.get("alert_id"),
                    )
                    pts = parse_packets(body.get("packets") or [])
                    now = parse_timestamp(body["now"]) if body.get("now") else None
                    tracked = engine.on_alert_popped(cand, pts, now=now)
                    self._send_json(HTTPStatus.OK, serialize_tracked_alert(tracked))
                    return

                if path == "/v1/alerts/recheck":
                    alert_id = str(body["alert_id"])
                    pts = parse_packets(body.get("packets") or [])
                    now = parse_timestamp(body["now"]) if body.get("now") else None
                    tracked = engine.recheck_alert(alert_id, pts, now=now)
                    self._send_json(HTTPStatus.OK, serialize_tracked_alert(tracked))
                    return

                if path == "/v1/eod/reconcile":
                    pkts_map = {
                        str(aid): parse_packets(raw_pts)
                        for aid, raw_pts in (body.get("packets_by_asset") or {}).items()
                    }
                    eod_ts = parse_timestamp(body["eod_ts"]) if body.get("eod_ts") else datetime.now(timezone.utc)
                    processed = engine.run_eod_reconciliation(pkts_map, eod_ts=eod_ts)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "processed": len(processed),
                            "active_customer_alerts": [serialize_tracked_alert(a) for a in engine.active_customer_alerts()],
                            "nullified_alerts": [serialize_tracked_alert(a) for a in engine.nullified_alerts()],
                        },
                    )
                    return

                if path == "/v1/machines/calibrate":
                    aid = str(body["asset_id"])
                    cls_name = str(body.get("asset_class") or "excavator")
                    pts = parse_packets(body.get("history_packets") or [])
                    prof = engine.calibrate_machine(aid, cls_name, pts)
                    self._send_json(HTTPStatus.OK, {"profile": prof.__dict__})
                    return

                if path == "/v1/machines/hardware":
                    aid = str(body["asset_id"])
                    hw = parse_hardware_capability(body.get("hardware") or body)
                    engine.register_hardware(aid, hw)
                    self._send_json(HTTPStatus.OK, {"status": "registered", "asset_id": aid, "hardware": hw.__dict__})
                    return

                if path == "/v1/machines/feedback":
                    aid = str(body["asset_id"])
                    confirmed = bool(body["confirmed_theft"])
                    prof = engine.record_feedback(aid, confirmed_theft=confirmed)
                    self._send_json(HTTPStatus.OK, {"profile": prof.__dict__})
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {self.path}"})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    return DrainGuardHTTPHandler


def create_server(host: str = "0.0.0.0", port: int = 8787, db_path: str | None = None) -> ThreadingHTTPServer:
    store = SQLiteStore(db_path) if db_path else None
    engine = DrainGuardEngine(store=store)
    return ThreadingHTTPServer((host, port), make_handler(engine))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run fuel-drain-guard HTTP sidecar server (zero external deps).")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--db", default="fuel_drain_guard.db", help="SQLite state file path (or empty for in-memory)")
    args = parser.parse_args()
    srv = create_server(args.host, args.port, db_path=(args.db or None))
    print(f"fuel-drain-guard HTTP sidecar listening on http://{args.host}:{args.port} (db={args.db or 'memory'})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.server_close()


if __name__ == "__main__":
    main()
