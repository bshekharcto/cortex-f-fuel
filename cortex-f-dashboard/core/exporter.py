"""Executive CSV & Multi-Sheet Excel (.xlsx) report exporters for Refuel, Consumption & Machine HMR."""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

IST_TZ = timezone(timedelta(hours=5, minutes=30))


def _filter_assets(assets: list[dict[str, Any]], site: str = "", asset_class: str = "") -> list[dict[str, Any]]:
    s_f = (site or "").strip().upper()
    c_f = (asset_class or "").strip().upper()
    out = []
    for a in assets:
        if s_f and s_f != "ALL" and str(a.get("site") or "").strip().upper() != s_f:
            continue
        if c_f and c_f != "ALL" and str(a.get("assetClass") or "").strip().upper() != c_f:
            continue
        out.append(a)
    return out


def build_refuel_rows(
    payload: dict[str, Any],
    *,
    diesel_rate: float,
    site: str = "",
    asset_class: str = "",
) -> tuple[list[str], list[list[Any]]]:
    headers = [
        "Date",
        "Shift",
        "Start Time (IST)",
        "End Time (IST)",
        "Duration (min)",
        "Equipment",
        "Asset ID",
        "Site",
        "Asset Class",
        "Fuel Added (L)",
        "Diesel Rate (INR/L)",
        "Est. Cost (INR)",
        "Current Tank (L)",
        "Location",
        "Sensor Cap Flag",
        "Operational Note",
    ]
    assets = _filter_assets(payload.get("assets") or [], site=site, asset_class=asset_class)
    allowed_keys = {str(a.get("name") or "").strip().upper() for a in assets}
    rows: list[list[Any]] = []
    for f in payload.get("refuelLog") or []:
        vk = str(f.get("vehicle") or "").strip().upper()
        if allowed_keys and vk not in allowed_keys:
            continue
        vol = round(float(f.get("volumeL") or 0.0), 1)
        cost = round(vol * diesel_rate, 2)
        cap_flag = f"Max Cap {f.get('ceilingLabel') or ''}".strip() if f.get("ceilingClipped") else "Normal"
        rows.append([
            f.get("date") or "",
            f.get("shift") or "",
            f.get("startTime") or "",
            f.get("endTime") or "",
            f.get("durationMin") if f.get("durationMin") is not None else "",
            f.get("vehicle") or "",
            f.get("assetId") or "",
            f.get("site") or "",
            f.get("assetClass") or "",
            vol,
            round(diesel_rate, 2),
            cost,
            round(float(f.get("currentFuelL") or 0.0), 1),
            f.get("shortLocation") or f.get("address") or "",
            cap_flag,
            f.get("ceilingNote") or "",
        ])
    return headers, rows


def build_consumption_rows(
    payload: dict[str, Any],
    *,
    diesel_rate: float,
    site: str = "",
    asset_class: str = "",
) -> tuple[list[str], list[list[Any]], list[str], list[list[Any]]]:
    summary_headers = [
        "Equipment",
        "Asset ID",
        "IMEI",
        "Site",
        "Asset Class",
        "SMR Open (L)",
        "Refueled (L)",
        "Drained (L)",
        "Consumed (L)",
        "CMR Close (L)",
        "Est. Cost (INR)",
        "Est. CO2 (kg)",
        "Live-Fuel HMR (hrs)",
        "Ignition ON (hrs)",
        "Fuel Burn Rate (L/hr)",
        "Status",
    ]
    assets = _filter_assets(payload.get("assets") or [], site=site, asset_class=asset_class)
    assets_sorted = sorted(assets, key=lambda x: float(x.get("totalFuelConsumption") or 0), reverse=True)

    # Count drains per asset from fuelEvents (includes live-detected drains)
    drain_by_k: dict[str, float] = {}
    for ev in payload.get("fuelEvents") or []:
        if str(ev.get("event") or "").strip().lower().startswith("drain"):
            vk = str(ev.get("vehicle") or "").strip().upper()
            drain_by_k[vk] = drain_by_k.get(vk, 0.0) + float(ev.get("volume") or 0.0)

    summary_rows: list[list[Any]] = []
    for a in assets_sorted:
        nm = str(a.get("name") or "").strip()
        k = nm.upper()
        cons = round(float(a.get("totalFuelConsumption") or 0.0), 1)
        pos_cons = max(0.0, cons)
        drn = round(max(float(a.get("drainingTotal") or 0.0), drain_by_k.get(k, 0.0)), 1)
        hmr = a.get("hmr") or {}
        fuel_hrs = round(float(hmr.get("periodFuelHmrHrs") or 0.0), 2)
        ign_hrs = round(float(a.get("engineOnSec") or 0.0) / 3600.0, 2)
        rate = round(float(hmr.get("fuelBurnRateLhr") or a.get("avgHourlyConsumption") or 0.0), 2)
        pc = a.get("probeCeiling")
        if drn > 0:
            st_lbl = f"Drain (-{drn:.1f} L)"
        elif pc and pc.get("isPinnedNow") and cons <= 0:
            st_lbl = f"Full Cap ({pc.get('ceilingLabel') or 'Max'})"
        elif cons < -0.5:
            st_lbl = "Calibration Drift"
        elif cons == 0 and float(a.get("currentFuelLevel") or 0) == 0:
            st_lbl = "No LLS Fuel Data"
        else:
            st_lbl = "Healthy"

        summary_rows.append([
            nm,
            a.get("id") or "",
            a.get("imei") or "",
            a.get("site") or "",
            a.get("assetClass") or "",
            round(float(a.get("initialFuelLevel") or 0.0), 1),
            round(float(a.get("refuelingTotal") or 0.0), 1),
            drn,
            cons,
            round(float(a.get("currentFuelLevel") or 0.0), 1),
            round(pos_cons * diesel_rate, 2),
            round(pos_cons * 2.68, 1),
            fuel_hrs,
            ign_hrs,
            rate,
            st_lbl,
        ])

    daily_headers = [
        "Date",
        "Equipment",
        "Site",
        "SMR Open (L)",
        "Refueled (L)",
        "Drained (L)",
        "Consumed (L)",
        "CMR Close (L)",
        "Est. Cost (INR)",
        "Live-Fuel HMR (hrs)",
        "Ignition ON (DD:HH:MM:SS)",
    ]
    rep_map_raw = payload.get("consumptionReport") or {}
    rep_by_up = {str(k).strip().upper(): v for k, v in rep_map_raw.items() if isinstance(v, list)}
    daily_rows: list[list[Any]] = []
    for a in assets_sorted:
        nm = str(a.get("name") or "").strip()
        k = nm.upper()
        hmr_daily = (a.get("hmr") or {}).get("dailyFuelHmr") or {}
        for r in rep_by_up.get(k, []):
            if not isinstance(r, dict) or r.get("recordType") == "TOTAL" or not r.get("date"):
                continue
            d_s = str(r.get("date"))[:10]
            cons_d = round(float(r.get("actualConsumption") or 0.0), 1)
            daily_rows.append([
                d_s,
                nm,
                a.get("site") or "",
                round(float(r.get("initialVolume") or 0.0), 1),
                round(float(r.get("refuelingVolume") or 0.0), 1),
                round(float(r.get("drainingVolume") or 0.0), 1),
                cons_d,
                round(float(r.get("finalVolume") or 0.0), 1),
                round(max(0.0, cons_d) * diesel_rate, 2),
                round(float(hmr_daily.get(d_s) or 0.0), 2),
                r.get("engineOperationTime") or "00:00:00:00",
            ])
    daily_rows.sort(key=lambda x: (x[0], x[1]))
    return summary_headers, summary_rows, daily_headers, daily_rows


def build_hmr_rows(
    payload: dict[str, Any],
    *,
    diesel_rate: float,
    site: str = "",
    asset_class: str = "",
) -> tuple[list[str], list[list[Any]], list[str], list[list[Any]]]:
    summary_headers = [
        "Equipment",
        "Asset ID",
        "IMEI",
        "Site",
        "Asset Class",
        "Base HMR (hrs)",
        "Base Date",
        "Opening HMR (hrs)",
        "Live-Fuel Run (hrs)",
        "Closing / Current HMR (hrs)",
        "Ignition ON (hrs)",
        "Variance (Ign - Fuel hrs)",
        "Alignment Status",
        "Fuel Consumed (L)",
        "Fuel Burn Rate (L/hr)",
        "Est. Cost (INR)",
    ]
    assets = _filter_assets(payload.get("assets") or [], site=site, asset_class=asset_class)
    assets_sorted = sorted(
        assets,
        key=lambda x: float(((x.get("hmr") or {}).get("periodFuelHmrHrs")) or 0),
        reverse=True,
    )
    summary_rows: list[list[Any]] = []
    daily_headers = ["Date", "Equipment", "Asset ID", "Site", "Live-Fuel HMR (hrs)"]
    daily_rows: list[list[Any]] = []

    for a in assets_sorted:
        nm = str(a.get("name") or "").strip()
        hmr = a.get("hmr") or {}
        cons = round(float(a.get("totalFuelConsumption") or 0.0), 1)
        summary_rows.append([
            nm,
            a.get("id") or "",
            a.get("imei") or "",
            a.get("site") or "",
            a.get("assetClass") or "",
            hmr.get("baseHmr") if hmr.get("baseHmr") is not None else "",
            hmr.get("baseDate") or "",
            hmr.get("openingHmr") if hmr.get("openingHmr") is not None else "",
            round(float(hmr.get("periodFuelHmrHrs") or 0.0), 2),
            hmr.get("closingHmr") if hmr.get("closingHmr") is not None else "",
            round(float(hmr.get("ignitionHrs") or 0.0), 2),
            round(float(hmr.get("hmrVarianceHrs") or 0.0), 2),
            hmr.get("alignmentLabel") or "Aligned",
            cons,
            round(float(hmr.get("fuelBurnRateLhr") or 0.0), 2),
            round(max(0.0, cons) * diesel_rate, 2),
        ])
        for d_s, hrs in sorted((hmr.get("dailyFuelHmr") or {}).items()):
            daily_rows.append([d_s, nm, a.get("id") or "", a.get("site") or "", round(float(hrs or 0.0), 2)])

    daily_rows.sort(key=lambda x: (x[0], x[1]))
    return summary_headers, summary_rows, daily_headers, daily_rows


def render_csv_bytes(
    headers: list[str],
    rows: list[list[Any]],
    *,
    meta_lines: list[list[str]] | None = None,
    secondary_title: str = "",
    secondary_headers: list[str] | None = None,
    secondary_rows: list[list[Any]] | None = None,
) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    if meta_lines:
        for ml in meta_lines:
            writer.writerow(ml)
        writer.writerow([])
    writer.writerow(headers)
    for r in rows:
        writer.writerow(r)
    if secondary_headers and secondary_rows:
        writer.writerow([])
        if secondary_title:
            writer.writerow([secondary_title])
        writer.writerow(secondary_headers)
        for r in secondary_rows:
            writer.writerow(r)
    # UTF-8 with BOM so Microsoft Excel on Windows displays ₹ and Unicode cleanly
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _write_styled_sheet(
    ws: Any,
    *,
    title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list[Any]],
    sum_cols: set[int] | None = None,
    sec_title: str = "",
    sec_headers: list[str] | None = None,
    sec_rows: list[list[Any]] | None = None,
) -> None:
    navy_fill = PatternFill("solid", fgColor="1E293B")
    sub_fill = PatternFill("solid", fgColor="F1F5F9")
    tot_fill = PatternFill("solid", fgColor="EEF2FF")
    thin_side = Side(style="thin", color="CBD5E1")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    ws["A1"] = title
    ws["A1"].font = Font(name="Calibri", size=13, bold=True, color="0F172A")
    ws["A2"] = subtitle
    ws["A2"].font = Font(name="Calibri", size=10, color="475569")

    hdr_row = 4
    for col_i, h in enumerate(headers, 1):
        cell = ws.cell(row=hdr_row, column=col_i, value=h)
        cell.fill = navy_fill
        cell.font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    ws.row_dimensions[hdr_row].height = 24
    ws.freeze_panes = f"A{hdr_row + 1}"

    cur_row = hdr_row + 1
    for r in rows:
        for col_i, val in enumerate(r, 1):
            c = ws.cell(row=cur_row, column=col_i, value=val)
            c.font = Font(name="Calibri", size=10, color="0F172A")
            c.border = border
            if isinstance(val, (int, float)):
                c.alignment = Alignment(horizontal="right")
                c.number_format = "#,##0.0" if isinstance(val, float) else "#,##0"
        cur_row += 1

    if rows and sum_cols:
        ws.cell(row=cur_row, column=1, value="TOTAL").font = Font(name="Calibri", size=10, bold=True, color="1E293B")
        for col_i in range(1, len(headers) + 1):
            tc = ws.cell(row=cur_row, column=col_i)
            tc.fill = tot_fill
            tc.border = border
            if col_i in sum_cols:
                total_val = round(sum(float(r[col_i - 1]) for r in rows if isinstance(r[col_i - 1], (int, float))), 2)
                tc.value = total_val
                tc.font = Font(name="Calibri", size=10, bold=True, color="1E293B")
                tc.alignment = Alignment(horizontal="right")
                tc.number_format = "#,##0.0"
        cur_row += 1

    if sec_headers and sec_rows:
        cur_row += 2
        ws.cell(row=cur_row, column=1, value=sec_title or "Daily Breakdown").font = Font(name="Calibri", size=11, bold=True, color="1E293B")
        cur_row += 1
        for col_i, h in enumerate(sec_headers, 1):
            cell = ws.cell(row=cur_row, column=col_i, value=h)
            cell.fill = sub_fill
            cell.font = Font(name="Calibri", size=10, bold=True, color="0F172A")
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = border
        cur_row += 1
        for r in sec_rows:
            for col_i, val in enumerate(r, 1):
                c = ws.cell(row=cur_row, column=col_i, value=val)
                c.font = Font(name="Calibri", size=10, color="0F172A")
                c.border = border
                if isinstance(val, (int, float)):
                    c.alignment = Alignment(horizontal="right")
                    c.number_format = "#,##0.0" if isinstance(val, float) else "#,##0"
            cur_row += 1

    # Auto-fit column widths cleanly
    max_cols = max(len(headers), len(sec_headers or []))
    for col_i in range(1, max_cols + 1):
        col_ltr = get_column_letter(col_i)
        max_len = 10
        for row_cells in ws.iter_rows(min_row=hdr_row, max_row=cur_row, min_col=col_i, max_col=col_i):
            val = row_cells[0].value
            if val is not None:
                max_len = max(max_len, min(42, len(str(val)) + 3))
        ws.column_dimensions[col_ltr].width = max_len


def render_xlsx_bytes(
    *,
    report_type: str,
    payload: dict[str, Any],
    tenant_label: str,
    start_s: str,
    end_s: str,
    diesel_rate: float,
    rate_label: str,
    site: str = "",
    asset_class: str = "",
) -> bytes:
    wb = Workbook()
    # Remove default sheet; we create named sheets cleanly
    wb.remove(wb.active)
    gen_ist = datetime.now(IST_TZ).strftime("%Y-%m-%d %H:%M IST")
    sub = f"Tenant: {tenant_label}  |  Window: {start_s} to {end_s}  |  Diesel Rate: INR {diesel_rate:.2f}/L ({rate_label})  |  Generated: {gen_ist}"

    if report_type in ("all", "consumption"):
        sh, sr, dh, dr = build_consumption_rows(payload, diesel_rate=diesel_rate, site=site, asset_class=asset_class)
        ws = wb.create_sheet("Consumption Report")
        _write_styled_sheet(
            ws,
            title="Cortex-F — Fleet Fuel Consumption Report",
            subtitle=sub,
            headers=sh,
            rows=sr,
            sum_cols={7, 8, 9, 11, 12, 13, 14},
            sec_title="Daily Per-Equipment Consumption Ledger",
            sec_headers=dh,
            sec_rows=dr,
        )

    if report_type in ("all", "refuel"):
        rh, rr = build_refuel_rows(payload, diesel_rate=diesel_rate, site=site, asset_class=asset_class)
        ws = wb.create_sheet("Refuel Report")
        _write_styled_sheet(
            ws,
            title="Cortex-F — Diesel Refueling & Dispense Report",
            subtitle=sub,
            headers=rh,
            rows=rr,
            sum_cols={10, 12},
        )

    if report_type in ("all", "hmr"):
        hh, hr, hdh, hdr = build_hmr_rows(payload, diesel_rate=diesel_rate, site=site, asset_class=asset_class)
        ws = wb.create_sheet("Machine HMR")
        _write_styled_sheet(
            ws,
            title="Cortex-F — Machine HMR Reading (As Per Live Fuel)",
            subtitle=sub,
            headers=hh,
            rows=hr,
            sum_cols={9, 11, 14, 16},
            sec_title="Daily Live-Fuel HMR Breakdown",
            sec_headers=hdh,
            sec_rows=hdr,
        )

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
