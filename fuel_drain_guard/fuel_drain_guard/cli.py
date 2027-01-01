"""CLI for running fuel-drain-guard replay checks on JSON alert + packet bundles."""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from .engine import DrainGuardEngine
from .models import DrainCandidate, FuelPacket, HardwareCapability


def _parse_dt(val: str) -> datetime:
    s = val.strip().replace("Z", "+00:00")
    return datetime.fromisoformat(s)


def run_bundle(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    engine = DrainGuardEngine()
    packets_by_asset: dict[str, list[FuelPacket]] = {}

    for aid, hw_d in (bundle.get("hardware") or {}).items():
        engine.register_hardware(
            str(aid),
            HardwareCapability(
                has_dual_lls=bool(hw_d.get("has_dual_lls")),
                has_imu_tilt=bool(hw_d.get("has_imu_tilt")),
                max_safe_tilt_deg=float(hw_d.get("max_safe_tilt_deg", 8.0)),
                max_dual_probe_divergence_l=float(hw_d.get("max_dual_probe_divergence_l", 15.0)),
            ),
        )

    for aid, raw_pts in (bundle.get("packets_by_asset") or {}).items():
        pts = [
            FuelPacket(
                ts=_parse_dt(p["ts"]),
                fuel_l=float(p["fuel_l"]),
                ignition=p.get("ignition"),
                lat=p.get("lat"),
                lon=p.get("lon"),
                alt_m=p.get("alt_m"),
                speed_kph=p.get("speed_kph"),
                probe1_l=p.get("probe1_l"),
                probe2_l=p.get("probe2_l"),
                pitch_deg=p.get("pitch_deg"),
                roll_deg=p.get("roll_deg"),
            )
            for p in raw_pts
        ]
        packets_by_asset[str(aid)] = pts

    for aid, hist in (bundle.get("history_by_asset") or {}).items():
        pts = [
            FuelPacket(ts=_parse_dt(p["ts"]), fuel_l=float(p["fuel_l"]), ignition=p.get("ignition"))
            for p in hist
        ]
        cls_name = (bundle.get("asset_classes") or {}).get(str(aid), "excavator")
        engine.calibrate_machine(str(aid), cls_name, pts)

    results = []
    for raw_a in bundle.get("alerts") or []:
        cand = DrainCandidate(
            alert_id=str(raw_a["alert_id"]),
            asset_id=str(raw_a["asset_id"]),
            asset_name=str(raw_a.get("asset_name") or raw_a["asset_id"]),
            asset_class=str(raw_a.get("asset_class") or "excavator"),
            start_ts=_parse_dt(raw_a["start_ts"]),
            end_ts=_parse_dt(raw_a["end_ts"]),
            volume_l=float(raw_a["volume_l"]),
            source=str(raw_a.get("source") or "upstream_omnicomm"),
            address=str(raw_a.get("address") or ""),
        )
        tracked = engine.evaluate_full_lifecycle(cand, packets_by_asset.get(cand.asset_id, []))
        results.append(
            {
                "alert_id": cand.alert_id,
                "asset_name": cand.asset_name,
                "volume_l": cand.volume_l,
                "final_state": tracked.state.value,
                "confidence_score": tracked.confidence_score,
                "reasons": [r.value for r in tracked.reasons],
                "explanation": tracked.latest_explanation,
                "checkpoints": [
                    {
                        "label": h.checkpoint_label,
                        "state": h.state.value,
                        "rebound_pct": h.metrics.rebound_pct,
                        "gps_disp_m": h.metrics.gps_displacement_m,
                        "alt_delta_m": h.metrics.altitude_delta_m,
                    }
                    for h in tracked.history
                ],
            }
        )
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Run fuel-drain-guard 4-layer drain alert verification on a JSON bundle.")
    parser.add_argument("input_json", type=Path, help="Path to JSON bundle containing alerts and packets_by_asset.")
    args = parser.parse_args()
    bundle = json.loads(args.input_json.read_text(encoding="utf-8"))
    out = run_bundle(bundle)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
