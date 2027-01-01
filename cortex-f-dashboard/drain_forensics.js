/* ============================================================================
 * Cortex-F | Drain Forensics & Traceability Module
 * 4-Level Investigation Flow: Alert -> Queue -> Forensic Case File -> Packets & PDF Report
 * 100% Live Beta APIs via FastAPI (/api/cortex/drain-list, /drain-forensics, /drain-cases)
 * ============================================================================ */

const DF_STATE = {
  rangeMode: "active", // "active" | "30d" | "90d"
  filter: "ALL", // ALL | PENDING | CONFIRMED_THEFT | NIGHT | REPEAT
  search: "",
  incidents: [],
  summary: null,
  dateRange: null,
  selectedCaseKey: null,
  forensicData: null,
  pktFilter: "window5m", // window5m | all | drops
  expandedSeq: null,
  chart: null,
  miniMap: null,
  miniLayers: null,
  draftStatus: "PENDING",
  loadingSeq: 0,
};

const CASE_STATUS_META = {
  PENDING: { label: "Pending", cls: "badge-neutral", dot: "pending" },
  UNDER_INVESTIGATION: { label: "Investigating", cls: "badge-indigo", dot: "investigating" },
  CONFIRMED_THEFT: { label: "Confirmed Theft", cls: "badge-negative", dot: "theft" },
  AUTHORIZED_TRANSFER: { label: "Authorized", cls: "badge-teal", dot: "authorized" },
  FALSE_ALARM_SLOSH: { label: "Slosh / False", cls: "badge-neutral", dot: "slosh" },
};

function _dfToast(msg, tone = "info") {
  if (typeof window.showCortexToast === "function") window.showCortexToast(msg, tone);
}

function _dfFmtInr(liters) {
  if (typeof fmtINR === "function") return fmtINR(liters);
  const r = typeof dieselRate === "number" ? dieselRate : 98.38;
  return "₹" + Math.round(Math.abs(liters || 0) * r).toLocaleString("en-IN");
}

function _dfEsc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function _dfFmtDur(sec) {
  const s = Math.max(0, Math.round(Number(sec || 0)));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return m > 0 ? `${m}m ${rem}s` : `${rem}s`;
}

function _dfIstDateOffset(daysOffset) {
  const ms = Date.now() + 5.5 * 3600 * 1000 + daysOffset * 86400000;
  return new Date(ms).toISOString().slice(0, 10);
}

// ----------------------------------------------------------------------------
// Entry Point: Open Drain Forensics from ANY Drain Alert Across Cortex-F
// ----------------------------------------------------------------------------
async function initDrainForensicsView(targetIncident = null, preferMode = null) {
  if (preferMode) {
    DF_STATE.rangeMode = preferMode;
  } else if (targetIncident && targetIncident.startTime) {
    const dIso = String(targetIncident.startTime).slice(0, 10);
    const curStart = RAW?.dateRange?.start || "";
    const curEnd = RAW?.dateRange?.end || "";
    if (!curStart || dIso < curStart || dIso > curEnd) {
      DF_STATE.rangeMode = "30d";
    }
  }
  _syncDfRangePills();
  await loadDrainIncidentQueue(false, targetIncident);
}

async function openDrainForensics(target = null) {
  // target may be { assetId, vehicle, startTime, endTime, volume, address } or null
  switchView("drains", true, true);
  await initDrainForensicsView(target, null);
}

function _syncDfRangePills() {
  document.querySelectorAll("#df-range-pills .noc-mini-pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.rm === DF_STATE.rangeMode);
  });
}

async function setDfRangeMode(mode, btn) {
  DF_STATE.rangeMode = mode;
  _syncDfRangePills();
  await loadDrainIncidentQueue(false, null);
}

function setDfQueueFilter(f, btn) {
  DF_STATE.filter = f;
  if (btn) {
    btn.parentElement.querySelectorAll(".noc-mini-pill").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
  }
  renderDrainQueueList();
}

function onDfQueueSearch(val) {
  DF_STATE.search = (val || "").trim().toLowerCase();
  renderDrainQueueList();
}

function _resolveDfRangeDates() {
  if (DF_STATE.rangeMode === "30d") {
    return { start: _dfIstDateOffset(-29), end: _dfIstDateOffset(0), label: "Last 30D" };
  }
  if (DF_STATE.rangeMode === "90d") {
    return { start: _dfIstDateOffset(-89), end: _dfIstDateOffset(0), label: "Last 90D" };
  }
  const s = RAW?.dateRange?.start || _dfIstDateOffset(0);
  const e = RAW?.dateRange?.end || _dfIstDateOffset(0);
  return { start: s, end: e, label: s === e ? "Today (1D)" : `${s} → ${e}` };
}

async function loadDrainIncidentQueue(forceRefresh = false, targetIncident = null) {
  const listEl = document.getElementById("df-queue-list");
  const kpiEl = document.getElementById("df-queue-kpis");
  if (!listEl) return;

  const { start, end, label } = _resolveDfRangeDates();
  listEl.innerHTML = `<div style="padding:26px 14px;text-align:center;color:var(--cx-text-muted);font-size:12px">Scanning drain incidents (${_dfEsc(label)})...</div>`;

  try {
    const url = `/api/cortex/drain-list?startDate=${encodeURIComponent(start)}&endDate=${encodeURIComponent(end)}${forceRefresh ? "&refresh=1" : ""}`;
    const res = await (window.cortexFetch || fetch)(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    DF_STATE.incidents = data.incidents || [];
    DF_STATE.summary = data.summary || {};
    DF_STATE.dateRange = data.dateRange || { start, end };
    DF_STATE.guardSuppressed = data.guardSuppressed || [];

    // Update sidebar badge
    const navBadge = document.getElementById("nav-drains-badge");
    if (navBadge) {
      const cnt = DF_STATE.incidents.length;
      navBadge.textContent = cnt;
      navBadge.style.display = cnt > 0 ? "inline-flex" : "none";
    }

    renderDrainQueueKpis();
    renderDrainQueueList();

    // Pick requested target incident, or first incident in queue
    let pick = null;
    if (targetIncident) {
      const tVeh = (targetIncident.vehicle || "").trim().toUpperCase();
      const tSt = String(targetIncident.startTime || "").slice(0, 16);
      pick =
        DF_STATE.incidents.find((x) => tVeh && x.vehicle.toUpperCase() === tVeh && tSt && x.startTime.startsWith(tSt)) ||
        DF_STATE.incidents.find((x) => targetIncident.assetId && x.assetId === targetIncident.assetId) ||
        DF_STATE.incidents.find((x) => tVeh && x.vehicle.toUpperCase() === tVeh);
    }
    if (!pick && DF_STATE.selectedCaseKey) {
      pick = DF_STATE.incidents.find((x) => x.caseKey === DF_STATE.selectedCaseKey);
    }
    if (!pick && DF_STATE.incidents.length) {
      pick = DF_STATE.incidents[0];
    }

    if (pick) {
      await selectDrainIncident(pick.caseKey);
    } else if (targetIncident && targetIncident.assetId && targetIncident.startTime) {
      // Direct deep-link even if outside list
      await loadForensicCaseDirect(targetIncident);
    } else {
      renderEmptyForensicPane(label);
    }
  } catch (err) {
    listEl.innerHTML = `<div style="padding:20px;text-align:center;color:var(--cx-red);font-size:12px">Failed to load drains: ${_dfEsc(err.message)}</div>`;
    if (kpiEl) kpiEl.innerHTML = "";
  }
}

function renderDrainQueueKpis() {
  const el = document.getElementById("df-queue-kpis");
  if (!el) return;
  const sm = DF_STATE.summary || {};
  const supCnt = Number(sm.guardSuppressedCount || 0);
  const supTip = (DF_STATE.guardSuppressed || [])
    .slice(0, 8)
    .map((s) => `${s.vehicle} (${s.startTime.slice(5, 16)}, -${s.volumeL}L): ${(s.reasons || []).join(", ")}`)
    .join("&#10;");
  el.innerHTML = `
    <div class="df-mini-kpi">
      <div class="v">${sm.totalDrains || 0}</div>
      <div class="l">Drains</div>
    </div>
    <div class="df-mini-kpi">
      <div class="v">${(sm.totalVolumeL || 0).toFixed(1)} L</div>
      <div class="l">Lost</div>
    </div>
    <div class="df-mini-kpi">
      <div class="v">${_dfFmtInr(sm.totalVolumeL || 0)}</div>
      <div class="l">Est. Loss</div>
    </div>
    <div class="df-mini-kpi">
      <div class="v">${sm.unreviewedCount || 0}</div>
      <div class="l">Pending</div>
    </div>
    ${
      supCnt > 0
        ? `<div style="grid-column:1 / -1;font-size:11px;color:var(--cx-text-muted);background:var(--cx-surface-soft);border:1px solid var(--cx-border);border-radius:7px;padding:5px 9px;display:flex;justify-content:space-between;align-items:center" title="${supTip}">
             <span>Drain Guard active · <strong>${supCnt}</strong> false tilt/rebound alert${supCnt === 1 ? "" : "s"} auto-nullified</span>
             <span class="mono" style="font-size:10px;color:var(--cx-green)">L1–L4</span>
           </div>`
        : ""
    }
  `;
}

function renderDrainQueueList() {
  const el = document.getElementById("df-queue-list");
  if (!el) return;

  const filtered = (DF_STATE.incidents || []).filter((inc) => {
    if (DF_STATE.filter === "PENDING" && inc.caseStatus !== "PENDING") return false;
    if (DF_STATE.filter === "CONFIRMED_THEFT" && inc.caseStatus !== "CONFIRMED_THEFT") return false;
    if (DF_STATE.filter === "NIGHT" && inc.shift !== "S3") return false;
    if (DF_STATE.filter === "REPEAT" && (inc.repeatCount || 1) < 2) return false;
    if (DF_STATE.search) {
      const hay = `${inc.vehicle} ${inc.site} ${inc.assetClass} ${inc.date} ${inc.caseId} ${inc.address}`.toLowerCase();
      if (!hay.includes(DF_STATE.search)) return false;
    }
    return true;
  });

  if (!filtered.length) {
    const canExpand30 = DF_STATE.rangeMode === "active";
    el.innerHTML = `
      <div style="padding:24px 14px;text-align:center">
        <div style="font-size:13px;font-weight:600;color:var(--cx-text-strong);margin-bottom:4px">
          ${DF_STATE.incidents.length ? "No drains match this filter" : "Zero Drain Events in This Window"}
        </div>
        <div style="font-size:11.5px;color:var(--cx-text-muted);margin-bottom:12px">
          ${DF_STATE.incidents.length ? "Try clearing the filter or search query." : "All monitored tanks look clean for the active dates."}
        </div>
        ${canExpand30 ? `<button class="btn btn-primary" style="font-size:11.5px;padding:6px 12px" onclick="setDfRangeMode('30d')">Scan Last 30 Days →</button>` : ""}
      </div>`;
    return;
  }

  el.innerHTML = filtered
    .map((inc) => {
      const act = inc.caseKey === DF_STATE.selectedCaseKey;
      const stMeta = CASE_STATUS_META[inc.caseStatus] || CASE_STATUS_META.PENDING;
      const shiftTxt = inc.shift === "S3" ? "S3 Night" : inc.shift;
      const repTxt = inc.repeatCount >= 2 ? ` · ${inc.repeatCount}× repeat` : "";
      return `
        <button class="df-inc-card ${act ? "active" : ""}" onclick="selectDrainIncident('${_dfEsc(inc.caseKey)}')">
          <div class="df-inc-top">
            <span class="df-inc-veh">${_dfEsc(inc.vehicle)}</span>
            <span class="df-inc-vol mono">-${inc.volumeL.toFixed(1)} L</span>
          </div>
          <div class="df-inc-sub">
            <span>${_dfEsc(inc.site)} · ${_dfEsc(inc.date.slice(5))} ${inc.timeClock.slice(0, 5)}</span>
            <span class="mono" style="color:var(--cx-text)">${_dfFmtInr(inc.volumeL)}</span>
          </div>
          <div class="df-inc-meta">
            <span>${shiftTxt}${repTxt}</span>
            <span style="display:inline-flex;align-items:center;gap:5px"><span class="df-dot ${stMeta.dot || "pending"}"></span>${stMeta.label}</span>
          </div>
        </button>`;
    })
    .join("");
}

function renderEmptyForensicPane(label) {
  const main = document.getElementById("df-case-workspace");
  if (!main) return;
  main.innerHTML = `
    <div class="cx-card" style="padding:48px 28px;text-align:center">
      <div style="width:48px;height:48px;border-radius:50%;background:var(--cx-green-soft);color:var(--cx-green);display:flex;align-items:center;justify-content:center;margin:0 auto 14px">
        <i data-lucide="shield-check" style="width:24px;height:24px"></i>
      </div>
      <div style="font-size:16px;font-weight:700;color:var(--cx-text-strong)">No Drain Incidents in ${_dfEsc(label)}</div>
      <div style="font-size:12.5px;color:var(--cx-text-muted);max-width:460px;margin:6px auto 18px">
        Zero draining alerts were reported for this date range. Expand the forensic scan to the last 30 or 90 days to audit historical pilferage events and repeat-offender machines.
      </div>
      <div style="display:flex;gap:8px;justify-content:center;flex-wrap:wrap">
        <button class="btn btn-primary" onclick="setDfRangeMode('30d')">Scan Last 30 Days</button>
        <button class="btn btn-secondary" onclick="setDfRangeMode('90d')">Scan Last 90 Days</button>
      </div>
    </div>`;
  if (typeof lucide !== "undefined") lucide.createIcons();
}

// ----------------------------------------------------------------------------
// Level 2: Load & Render Single-Incident Forensic Case File
// ----------------------------------------------------------------------------
async function selectDrainIncident(caseKey) {
  const inc = DF_STATE.incidents.find((x) => x.caseKey === caseKey);
  if (!inc) return;
  DF_STATE.selectedCaseKey = caseKey;
  DF_STATE.expandedSeq = null;
  DF_STATE.pktFilter = "window5m";
  renderDrainQueueList();
  await loadForensicCaseDirect(inc);
}

async function loadForensicCaseDirect(inc) {
  const main = document.getElementById("df-case-workspace");
  if (!main) return;
  const seq = ++DF_STATE.loadingSeq;

  if (!inc.assetId) {
    main.innerHTML = `<div class="cx-card" style="padding:30px;text-align:center;color:var(--cx-orange)">Asset ID not mapped for <strong>${_dfEsc(inc.vehicle)}</strong>. Cannot pull raw LLS packets.</div>`;
    return;
  }

  main.innerHTML = `
    <div class="cx-card" style="padding:36px 24px;text-align:center">
      <div style="display:inline-flex;align-items:center;gap:9px;color:var(--cx-primary);font-weight:600;font-size:13.5px">
        <i data-lucide="loader-2" class="cx-spin" style="width:18px;height:18px"></i>
        <span>Building Forensic Case File for ${_dfEsc(inc.vehicle)} (${_dfEsc(inc.startTime)})...</span>
      </div>
      <div style="font-size:11.5px;color:var(--cx-text-muted);margin-top:6px">
        Pulling ±30m un-downsampled LLS fuel packets, ignition states, GPS trail, geofence containment &amp; 30-day repeat history...
      </div>
    </div>`;
  if (typeof lucide !== "undefined") lucide.createIcons();

  try {
    const qs = new URLSearchParams({
      assetId: String(inc.assetId),
      startTime: inc.startTime,
      endTime: inc.endTime || inc.startTime,
      volume: String(inc.volumeL || inc.volume || 1),
      address: inc.address || "",
      vehicle: inc.vehicle || "",
      windowMin: "30",
    });
    const res = await (window.cortexFetch || fetch)(`/api/cortex/drain-forensics?${qs.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (seq !== DF_STATE.loadingSeq) return;
    DF_STATE.forensicData = data;
    DF_STATE.draftStatus = data.caseStatus || "PENDING";
    renderForensicCaseFile(data);
  } catch (err) {
    if (seq !== DF_STATE.loadingSeq) return;
    main.innerHTML = `<div class="cx-card" style="padding:28px;text-align:center;color:var(--cx-red)">Failed to load forensic dossier: ${_dfEsc(err.message)}</div>`;
  }
}

function renderForensicCaseFile(data) {
  const main = document.getElementById("df-case-workspace");
  if (!main) return;
  const inc = data.incident;
  const f = data.forensics;
  const geo = data.geo;
  const cp = data.classProfile || f.classProfile || null;
  const maxClassBurn = Number(cp?.maxPhysicalBurnLhr ?? f.maxClassBurnLhr ?? 45);
  const cpLabel = cp?.classLabel || inc.assetClass || "Equipment";
  const cpStatSpd = Number(cp?.stationarySpeedKph ?? 1.5);
  const cpDwellR = Number(cp?.dwellRadiusM ?? geo?.dwell?.radiusM ?? 45);
  const rep = data.repeatHistory || { count30d: 0, totalVolume30dL: 0, events: [] };
  const rev = data.caseReview;
  const stMeta = CASE_STATUS_META[data.caseStatus || "PENDING"] || CASE_STATUS_META.PENDING;

  const vTone =
    f.verdict === "HIGH_CONFIDENCE_PILFERAGE"
      ? "pilferage"
      : f.verdict === "LIKELY_SLOSH_OR_TILT"
        ? "slosh"
        : "review";
  const vBadgeCls =
    f.verdict === "HIGH_CONFIDENCE_PILFERAGE"
      ? "badge-negative"
      : f.verdict === "LIKELY_SLOSH_OR_TILT"
        ? "badge-warning"
        : "badge-indigo";

  const recoveryTxt =
    f.recoveryL !== null
      ? `${f.recoveryL >= 0 ? "+" : ""}${f.recoveryL.toFixed(1)} L (${f.recoveryPct.toFixed(0)}%)`
      : "No post-30m pts";
  const recoverySub =
    f.postSettledL !== null
      ? `Settled: ${f.postSettledL.toFixed(1)} L · Net ${f.netSustainedLossL !== null ? "-" + Math.max(0, f.netSustainedLossL).toFixed(1) + " L" : "—"}`
      : "Insufficient post packets";

  const geoBadge = !geo.hasGps
    ? `<span class="badge badge-neutral">No GPS in window</span>`
    : geo.insideGeofence
      ? `<span class="badge badge-neutral">Inside · ${_dfEsc(geo.geofenceName)}</span>`
      : `<span class="badge badge-warning">Outside Mapped Geofence</span>`;

  const repeatStripHtml =
    rep.count30d >= 2
      ? `
      <div class="cx-card df-repeat-strip">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:8px">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <span class="df-dot theft"></span>
            <span style="font-size:12px;color:var(--cx-text-strong);font-weight:700">Repeat History · ${rep.count30d} drains in 30D</span>
            <span style="font-size:12px;color:var(--cx-text-muted)">(${rep.totalVolume30dL.toFixed(1)} L · ${_dfFmtInr(rep.totalVolume30dL)} cumulative)</span>
          </div>
          <span style="font-size:11px;color:var(--cx-text-muted)">Click any incident to compare</span>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          ${rep.events
            .map((e) => {
              const clickFn = `openSisterDrain('${_dfEsc(e.startTime)}','${_dfEsc(e.endTime)}',${e.volumeL},'${_dfEsc(e.address).replace(/'/g, "\\'")}')`;
              return `<button class="df-sister-chip ${e.isCurrent ? "current" : ""}" onclick="${clickFn}">
                <span class="mono">${e.date.slice(5)} ${e.clock}</span>
                <span style="color:var(--cx-text-muted)">${e.shift}</span>
                <span class="mono df-inc-vol">-${e.volumeL.toFixed(1)}L</span>
              </button>`;
            })
            .join("")}
        </div>
      </div>`
      : "";

  main.innerHTML = `
    <!-- A. Case Identity & Primary Actions -->
    <div class="cx-card" style="padding:14px 18px">
      <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap">
        <div>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <span class="badge badge-neutral mono">${_dfEsc(inc.caseId)}</span>
            <h2 style="font-size:17.5px;font-weight:700;color:var(--cx-text-strong)">${_dfEsc(inc.vehicle)}</h2>
            <span class="badge ${stMeta.cls}" id="df-case-status-pill">${stMeta.label}</span>
          </div>
          <div style="font-size:11.5px;color:var(--cx-text-muted);margin-top:4px;display:flex;gap:8px;flex-wrap:wrap;align-items:center">
            <span><strong>${_dfEsc(inc.site)}</strong> · ${_dfEsc(inc.assetClass)}</span>
            <span>·</span>
            <span class="mono">ID-${inc.assetId}${inc.imei ? " · IMEI " + _dfEsc(inc.imei) : ""}</span>
            <span>·</span>
            <span class="mono"><strong>${_dfEsc(inc.startTime)} → ${_dfEsc(inc.endTime.slice(11))} IST</strong> (${_dfFmtDur(f.durationSec)})</span>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
          <button class="btn btn-primary" onclick="printDrainForensicReport()" title="Generate clean printable PDF Incident Dossier">
            <i data-lucide="printer" style="width:14px;height:14px"></i> Print / PDF Report
          </button>
          <button class="btn btn-secondary" onclick="exportDrainPacketsCsv()" title="Download ±30 min raw packets CSV">
            <i data-lucide="download" style="width:14px;height:14px"></i> Evidence CSV
          </button>
          <button class="btn btn-secondary" onclick="openPacketsInCommandCenter('${_dfEsc(inc.vehicle).replace(/'/g, "\\'")}')" title="Open full-day Packet Inspector">
            Full Packets ↗
          </button>
          <button class="btn btn-secondary" onclick="openDrainOnFleetMap()" title="Replay this shift on Live Fleet Map">
            Map Replay ↗
          </button>
        </div>
      </div>
    </div>

    <!-- B. Automated AI Forensic Verdict Banner (Calm Surface + Left Semantic Rule) -->
    <div class="df-verdict-banner ${vTone}">
      <div class="df-verdict-head">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <span class="df-verdict-title">
            <span class="df-dot ${vTone === "pilferage" ? "theft" : vTone === "slosh" ? "pending" : "investigating"}"></span>
            ${_dfEsc(f.verdictLabel)}
          </span>
          <span class="badge badge-neutral mono">${f.confidencePct}% confidence</span>
          ${cp ? `<span class="badge badge-indigo mono" title="${_dfEsc(cp.rationale || '')}">${_dfEsc(cpLabel)} · ≥${Number(cp.drainMinVolumeL).toFixed(0)}L @ ≥${Number(cp.drainMinRateLhr).toFixed(0)}L/h · Dwell ±${cpDwellR.toFixed(0)}m</span>` : ""}
        </div>
        <div style="display:flex;align-items:baseline;gap:8px">
          <span class="mono df-inc-vol" style="font-size:18px;font-weight:700">-${inc.volumeL.toFixed(1)} L</span>
          <span class="mono" style="font-size:12.5px;font-weight:600;color:var(--cx-text-muted)">(${_dfFmtInr(inc.volumeL)})</span>
        </div>
      </div>
      <ul class="df-reasons-list">
        ${(f.reasons || []).map((r) => `<li>${_dfEsc(r)}</li>`).join("")}
      </ul>
    </div>

    <!-- C. 5-Box Objective Forensic Proof Strip -->
    <div class="df-proof-5">
      <div class="df-proof-box">
        <div class="k">1. Fuel Before → Drop</div>
        <div class="v mono">${f.preBaselineL !== null ? f.preBaselineL.toFixed(1) : "—"} → ${f.postImmediateL !== null ? f.postImmediateL.toFixed(1) : "—"} L</div>
        <div class="s">Reported: -${inc.volumeL.toFixed(1)} L${f.observedDropL !== null ? ` · Raw: -${f.observedDropL.toFixed(1)} L` : ""}</div>
      </div>
      <div class="df-proof-box">
        <div class="k">2. 30-Min Recovery Check</div>
        <div class="v mono">${recoveryTxt}</div>
        <div class="s">${recoverySub}</div>
      </div>
      <div class="df-proof-box">
        <div class="k">3. Drain Rate vs Burn</div>
        <div class="v mono">${f.drainRateLhr.toFixed(0)} L/hr</div>
        <div class="s">Duration ${_dfFmtDur(f.durationSec)} (${_dfEsc(cpLabel)} max ~${maxClassBurn.toFixed(0)} L/hr)</div>
      </div>
      <div class="df-proof-box">
        <div class="k">4. Engine &amp; Motion</div>
        <div class="v mono">IGN ${f.ignStateDuring} · ${f.avgSpeedKph !== null ? f.avgSpeedKph.toFixed(1) + " km/h" : "—"}</div>
        <div class="s">Status: ${f.statusDuring} · Stationary ≤${cpStatSpd.toFixed(1)} km/h · Dwell ±${cpDwellR.toFixed(0)}m</div>
      </div>
      <div class="df-proof-box">
        <div class="k">5. Location &amp; Shift</div>
        <div class="v" style="font-size:13.5px" title="${_dfEsc((geo.geofenceName || inc.address || inc.site || "Unknown Location") + (geo.hasGps ? ` (${geo.lat.toFixed(5)}, ${geo.lon.toFixed(5)})` : ""))}">${_dfEsc(geo.geofenceName || inc.address || inc.site || (geo.hasGps ? "Outside Mapped Zone" : "No GPS"))}</div>
        <div class="s" title="${_dfEsc(inc.shiftLabel)}">${_dfEsc(inc.shiftLabel)}${geo.hasGps ? ` · <span class="mono">${geo.lat.toFixed(4)}, ${geo.lon.toFixed(4)}</span>` : ""}</div>
      </div>
    </div>

    ${repeatStripHtml}

    <!-- D. Split Visual Evidence: Zoomed ±30m Drop Chart (Left) + Satellite GPS Pin Mini-Map (Right) -->
    <div class="df-evidence-grid">
      <div class="cx-card" style="padding:14px 16px">
        <div class="card-header" style="margin-bottom:8px">
          <div>
            <div class="card-title">Zoomed ±30 Min Raw Fuel Drop Curve</div>
            <div class="card-sub">Every 30s un-downsampled LLS reading · Crimson band = exact drain window (${_dfEsc(inc.startTime.slice(11))}–${_dfEsc(inc.endTime.slice(11))})</div>
          </div>
          <span class="badge badge-neutral mono">${(data.packets || []).length} raw pkts</span>
        </div>
        <div class="chart-wrap" style="height:255px"><canvas id="dfDropChart"></canvas></div>
      </div>

      <div class="cx-card" style="padding:14px 16px;display:flex;flex-direction:column">
        <div class="card-header" style="margin-bottom:8px">
          <div>
            <div class="card-title">Exact Satellite Location &amp; Dwell</div>
            <div class="card-sub">${geo.hasGps ? (geo.dwell ? `Stayed ${geo.dwell.totalMin >= 60 ? (geo.dwell.totalMin / 60).toFixed(1) + 'h' : geo.dwell.totalMin.toFixed(1) + 'm'} at spot (${geo.dwell.startTs.slice(11, 16)}–${geo.dwell.endTs.slice(11, 16)} IST) · ±${geo.dwell.maxDispDuringM}m drift` : `Snapped at ±${geo.gpsLagSec ?? 0}s · ±15m trail shown`) : "No GPS packets recorded near drain window"}</div>
          </div>
          ${geoBadge}
        </div>
        <div id="df-mini-map" style="height:215px;border-radius:9px;overflow:hidden;border:1px solid var(--cx-border);background:#0B1220"></div>
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:8px;font-size:11px;color:var(--cx-text-muted);flex-wrap:wrap">
          <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:260px" title="${_dfEsc(inc.address)}">${_dfEsc(geo.geofenceName || inc.address || inc.site)}</span>
          ${geo.hasGps ? `<a class="pkt-gps-link" href="https://maps.google.com/?q=${geo.lat},${geo.lon}" target="_blank" rel="noopener">Open Google Maps ↗</a>` : ""}
        </div>
      </div>
    </div>

    <!-- E. Level 3: Exact Raw Data Packet Proof Table (Crimson-Highlighted Drain Window) -->
    <div class="cx-card" style="padding:14px 18px">
      <div class="pkt-toolbar">
        <div>
          <div class="card-title">Exact Raw Data Packets (Before · During · After Drain)</div>
          <div class="card-sub">Crimson rows = exact packets inside drain window · Click any packet row to inspect raw JSON payload</div>
        </div>
        <div class="noc-mini-pills" id="df-pkt-filters">
          <button class="noc-mini-pill active" data-f="window5m" onclick="setDfPktFilter('window5m', this)">Drain Window (±5m)</button>
          <button class="noc-mini-pill" data-f="all" onclick="setDfPktFilter('all', this)">Full ±30m (${(data.packets || []).length})</button>
          <button class="noc-mini-pill" data-f="drops" onclick="setDfPktFilter('drops', this)">Drops Only (Δ &lt; -0.5L)</button>
        </div>
      </div>
      <div class="table-wrap" style="max-height:360px;overflow-y:auto;border:1px solid var(--cx-border);border-radius:9px">
        <table class="cx-table compact">
          <thead>
            <tr>
              <th>Phase</th>
              <th>Seq</th>
              <th>Timestamp (IST) / Epoch</th>
              <th class="num">Fuel Level (L)</th>
              <th class="num">Δ Fuel</th>
              <th class="num">Δt</th>
              <th class="num">Rate</th>
              <th>Ign</th>
              <th>Status</th>
              <th class="num">Speed</th>
              <th>GPS</th>
            </tr>
          </thead>
          <tbody id="df-pkt-tbody"></tbody>
        </table>
      </div>
    </div>

    <!-- F. Level 4: Supervisor Case Verdict & Audit Closure -->
    <div class="cx-card" style="padding:14px 18px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px">
        <div>
          <div class="card-title">Investigation Closure &amp; Audit Notes</div>
          <div class="card-sub">${rev ? `Last updated by <strong>${_dfEsc(rev.reviewedBy)}</strong> on ${_dfEsc(rev.reviewedAtIst)}` : "Classify this drain incident and attach supervisor notes for the audit trail"}</div>
        </div>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px" id="df-verdict-btns">
        ${[
          ["CONFIRMED_THEFT", "Confirmed Pilferage"],
          ["UNDER_INVESTIGATION", "Under Investigation"],
          ["AUTHORIZED_TRANSFER", "Authorized Transfer"],
          ["FALSE_ALARM_SLOSH", "False Alarm / Slosh"],
        ]
          .map(
            ([k, lbl]) =>
              `<button class="filter-chip ${DF_STATE.draftStatus === k ? "active" : ""}" data-st="${k}" onclick="selectDfDraftStatus('${k}', this)">${lbl}</button>`
          )
          .join("")}
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <input type="text" class="cx-input" id="df-case-notes" value="${_dfEsc(rev?.notes || "")}" placeholder="Add supervisor finding (e.g., fuel cap seal broken, verified with operator, slope slosh)..." style="flex:1;min-width:260px" />
        <button class="btn btn-primary" onclick="saveDrainCaseVerdict()">Save Case Verdict</button>
      </div>
    </div>
  `;

  if (typeof lucide !== "undefined") lucide.createIcons();
  renderForensicDropChart(data);
  renderForensicMiniMap(data);
  renderForensicPacketTable();
}

// ----------------------------------------------------------------------------
// Zoomed ±30m Forensic Fuel Drop Chart (with Crimson Drain Window Band)
// ----------------------------------------------------------------------------
const dfDrainBandPlugin = {
  id: "dfDrainBand",
  beforeDatasetsDraw(chart, args, opts) {
    if (!opts) return;
    const { ctx, chartArea, scales } = chart;
    if (!chartArea || !scales.x || !scales.y) return;
    ctx.save();
    ctx.beginPath();
    ctx.rect(chartArea.left, chartArea.top, chartArea.width, chartArea.height);
    ctx.clip();

    // Crimson shaded Drain Window
    if (opts.startMs && opts.endMs) {
      const x1 = scales.x.getPixelForValue(opts.startMs);
      const x2 = Math.max(x1 + 6, scales.x.getPixelForValue(opts.endMs));
      ctx.fillStyle = "rgba(194, 65, 59, 0.09)";
      ctx.fillRect(x1, chartArea.top, x2 - x1, chartArea.height);
      ctx.strokeStyle = "rgba(194, 65, 59, 0.55)";
      ctx.lineWidth = 1.5;
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(x1, chartArea.top);
      ctx.lineTo(x1, chartArea.bottom);
      ctx.moveTo(x2, chartArea.top);
      ctx.lineTo(x2, chartArea.bottom);
      ctx.stroke();
      ctx.setLineDash([]);
    }

    // Horizontal Pre-Drain Baseline & Post-30m Settled reference lines
    if (opts.preBaselineL != null) {
      const yPre = scales.y.getPixelForValue(opts.preBaselineL);
      ctx.strokeStyle = "rgba(79, 127, 240, 0.7)";
      ctx.lineWidth = 1.2;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(chartArea.left, yPre);
      ctx.lineTo(chartArea.right, yPre);
      ctx.stroke();
    }
    if (opts.postSettledL != null) {
      const yPost = scales.y.getPixelForValue(opts.postSettledL);
      ctx.strokeStyle = "rgba(231, 122, 45, 0.85)";
      ctx.lineWidth = 1.2;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(chartArea.left, yPost);
      ctx.lineTo(chartArea.right, yPost);
      ctx.stroke();
    }
    ctx.setLineDash([]);

    // Ignition transitions
    (opts.ignLines || []).forEach((it) => {
      const x = scales.x.getPixelForValue(Number(it[0]));
      if (x < chartArea.left || x > chartArea.right) return;
      ctx.strokeStyle = Number(it[1]) === 1 ? "rgba(67,165,102,0.75)" : "rgba(216,88,80,0.65)";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(x, chartArea.top);
      ctx.lineTo(x, chartArea.bottom);
      ctx.stroke();
    });
    ctx.restore();
  },
};

function renderForensicDropChart(data) {
  if (DF_STATE.chart) {
    DF_STATE.chart.destroy();
    DF_STATE.chart = null;
  }
  const canvas = document.getElementById("dfDropChart");
  if (!canvas) return;
  const pkts = (data.packets || []).filter((p) => p.fuelL !== null);
  const inc = data.incident;
  const f = data.forensics;
  const pal = typeof getChartPalette === "function" ? getChartPalette() : { grid: "#EEF2F7", gridFaint: "#F1F5F9", tick: "#64748B" };

  if (!pkts.length) {
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = pal.tick;
    ctx.font = "13px Inter, sans-serif";
    ctx.fillText("No raw LLS packets returned in ±30m window for this incident.", 20, 120);
    return;
  }

  const pts = pkts.map((p) => ({ x: p.tsMs, y: p.fuelL, phase: p.phase, deltaL: p.deltaL, clock: p.clock }));
  const ys = pts.map((p) => p.y);
  const yMin = Math.max(0, Math.floor((Math.min(...ys) - 18) / 10) * 10);
  const yMax = Math.ceil((Math.max(...ys) + 18) / 10) * 10;

  DF_STATE.chart = new Chart(canvas, {
    type: "line",
    plugins: [dfDrainBandPlugin],
    data: {
      datasets: [
        {
          label: "Raw Fuel Level (L)",
          data: pts,
          borderColor: "#4F7FF0",
          backgroundColor: "rgba(79,127,240,0.08)",
          fill: true,
          borderWidth: 2,
          tension: 0.08,
          pointRadius: pts.map((p) => (p.phase === "drain" ? 4.2 : 1.5)),
          pointBackgroundColor: pts.map((p) => (p.phase === "drain" ? "#D85850" : "#4F7FF0")),
          pointBorderColor: pts.map((p) => (p.phase === "drain" ? "#FFFFFF" : "#4F7FF0")),
          pointBorderWidth: 1.5,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "nearest", axis: "x", intersect: false },
      plugins: {
        legend: { display: false },
        dfDrainBand: {
          startMs: inc.startMs,
          endMs: inc.endMs,
          preBaselineL: f.preBaselineL,
          postSettledL: f.postSettledL,
          ignLines: data.ignTransitions || [],
        },
        tooltip: {
          callbacks: {
            title: (items) => {
              if (!items.length) return "";
              const d = new Date(items[0].parsed.x);
              return `${String(d.getUTCHours()).padStart(2, "0")}:${String(d.getUTCMinutes()).padStart(2, "0")}:${String(d.getUTCSeconds()).padStart(2, "0")} IST`;
            },
            label: (ctx) => {
              const raw = ctx.raw || {};
              const dl = raw.deltaL != null ? ` (Δ ${raw.deltaL >= 0 ? "+" : ""}${raw.deltaL.toFixed(2)} L)` : "";
              return `Fuel: ${ctx.parsed.y.toFixed(2)} L${dl}`;
            },
          },
        },
      },
      scales: {
        x: {
          type: "linear",
          grid: { color: pal.gridFaint },
          ticks: {
            color: pal.tick,
            maxTicksLimit: 9,
            font: { size: 10.5 },
            callback: (val) => {
              const d = new Date(val);
              return `${String(d.getUTCHours()).padStart(2, "0")}:${String(d.getUTCMinutes()).padStart(2, "0")}`;
            },
          },
        },
        y: {
          min: yMin,
          max: yMax,
          grid: { color: pal.grid },
          ticks: { color: pal.tick, font: { size: 10.5 }, callback: (v) => v + " L" },
        },
      },
    },
  });
}

// ----------------------------------------------------------------------------
// Live Satellite Mini-Map Pinned to Exact Drain Coordinate
// ----------------------------------------------------------------------------
function renderForensicMiniMap(data) {
  const el = document.getElementById("df-mini-map");
  if (!el || typeof L === "undefined") return;
  if (DF_STATE.miniMap) {
    try {
      DF_STATE.miniMap.remove();
    } catch (_) {}
    DF_STATE.miniMap = null;
  }

  const geo = data.geo || {};
  if (!geo.hasGps) {
    el.innerHTML = `<div style="height:100%;display:flex;align-items:center;justify-content:center;color:#94A3B8;font-size:12px">No GPS coordinates reported during this drain window</div>`;
    return;
  }

  const map = L.map(el, { zoomControl: true, attributionControl: false, maxZoom: 20 }).setView([geo.lat, geo.lon], 17);
  L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", {
    maxZoom: 20,
    maxNativeZoom: 18,
  }).addTo(map);

  // Nearby mine geofences
  (geo.nearbyGeofences || []).forEach((g) => {
    const col = g.color || "#5B5CF6";
    const style = { color: col, weight: 1.8, fillColor: col, fillOpacity: 0.14 };
    if (g.shape === "circle" && g.center && g.radiusM) {
      L.circle(g.center, { ...style, radius: g.radiusM }).bindTooltip(g.name).addTo(map);
    } else if (g.coordinates && g.coordinates.length >= 3) {
      L.polygon(g.coordinates, style).bindTooltip(g.name).addTo(map);
    }
  });

  // ±15 min approach/departure trail
  if (geo.trailCoords && geo.trailCoords.length >= 2) {
    L.polyline(geo.trailCoords, { color: "#60A5FA", weight: 3, opacity: 0.85, dashArray: "5 4" }).addTo(map);
  }

  // Pulsing crimson drain pin
  const drainIcon = L.divIcon({
    className: "cortex-refuel-pin",
    html: `<div class="rf-drop" style="background:#D85850;padding:3px 8px;font-size:11px">⚠ -${data.incident.volumeL.toFixed(1)}L</div>`,
    iconSize: [74, 24],
    iconAnchor: [37, 12],
  });
  L.marker([geo.lat, geo.lon], { icon: drainIcon })
    .bindTooltip(`<strong>${_dfEsc(data.incident.vehicle)}</strong><br/>Drain: -${data.incident.volumeL.toFixed(1)} L at ${_dfEsc(data.incident.startTime.slice(11))} IST`)
    .addTo(map);

  DF_STATE.miniMap = map;
  setTimeout(() => {
    try {
      map.invalidateSize();
    } catch (_) {}
  }, 150);
}

// ----------------------------------------------------------------------------
// Level 3: Exact Raw Packet Proof Table (Crimson-Highlighted Drain Window)
// ----------------------------------------------------------------------------
function setDfPktFilter(f, btn) {
  DF_STATE.pktFilter = f;
  DF_STATE.expandedSeq = null;
  if (btn) {
    btn.parentElement.querySelectorAll(".noc-mini-pill").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
  }
  renderForensicPacketTable();
}

function toggleDfPktExpand(seq) {
  DF_STATE.expandedSeq = DF_STATE.expandedSeq === seq ? null : seq;
  renderForensicPacketTable();
}

function renderForensicPacketTable() {
  const tbody = document.getElementById("df-pkt-tbody");
  const data = DF_STATE.forensicData;
  if (!tbody || !data) return;

  const inc = data.incident;
  const pkts = (data.packets || []).filter((p) => {
    if (DF_STATE.pktFilter === "window5m") {
      return p.tsMs >= inc.startMs - 5 * 60_000 && p.tsMs <= inc.endMs + 5 * 60_000;
    }
    if (DF_STATE.pktFilter === "drops") {
      return p.deltaL !== null && p.deltaL < -0.5;
    }
    return true;
  });

  if (!pkts.length) {
    tbody.innerHTML = `<tr><td colspan="11" style="text-align:center;padding:22px;color:var(--cx-text-muted)">No raw packets in this filter window. Try "Full ±30m".</td></tr>`;
    return;
  }

  tbody.innerHTML = pkts
    .map((p) => {
      const isDrain = p.phase === "drain";
      const isExp = DF_STATE.expandedSeq === p.seq;
      const phaseBadge =
        p.phase === "drain"
          ? `<span class="df-phase-txt drain">● DRAIN</span>`
          : p.phase === "pre"
            ? `<span class="df-phase-txt">PRE</span>`
            : `<span class="df-phase-txt">POST</span>`;
      const dCol =
        p.deltaL <= -5
          ? "#C2413B;font-weight:700"
          : p.deltaL < -0.5
            ? "var(--cx-text-strong);font-weight:600"
            : p.deltaL >= 5
              ? "var(--cx-green);font-weight:600"
              : "var(--cx-text-muted)";
      const gpsCell =
        p.lat != null && p.lon != null
          ? `<a class="pkt-gps-link" href="https://maps.google.com/?q=${p.lat},${p.lon}" target="_blank" rel="noopener" onclick="event.stopPropagation()">${p.lat.toFixed(5)}, ${p.lon.toFixed(5)}</a>`
          : `<span style="color:var(--cx-text-faint)">—</span>`;
      const ignCell = p.ign === 1 ? `<span class="mono" style="color:var(--cx-text-strong);font-weight:600">ON</span>` : p.ign === 0 ? `<span class="mono" style="color:var(--cx-text-muted)">OFF</span>` : `<span style="color:var(--cx-text-faint)">—</span>`;
      const stCell = p.status ? `<span class="mono" style="color:var(--cx-text-muted)">${p.status}</span>` : `<span style="color:var(--cx-text-faint)">—</span>`;

      const row = `
        <tr class="clickable ${isDrain ? "df-pkt-drain-row" : ""}" onclick="toggleDfPktExpand(${p.seq})" title="Click to inspect exact raw JSON packet">
          <td>${phaseBadge}</td>
          <td class="mono" style="color:var(--cx-text-faint)">${isExp ? "▾" : "▸"} #${p.seq}</td>
          <td class="mono" style="white-space:nowrap">
            <strong style="color:var(--cx-text-strong)">${p.ts}</strong>
            <div style="font-size:10px;color:var(--cx-text-faint)">${p.tsMs}</div>
          </td>
          <td class="num mono" style="font-weight:600">${p.fuelL.toFixed(2)} L</td>
          <td class="num mono" style="color:${dCol}">${p.deltaL >= 0 ? "+" : ""}${p.deltaL.toFixed(2)}</td>
          <td class="num mono" style="color:var(--cx-text-muted)">${p.dtSec.toFixed(0)}s</td>
          <td class="num mono" style="color:${p.rateLhr && p.rateLhr >= 120 ? '#C2413B;font-weight:600' : 'var(--cx-text-muted)'}">${p.rateLhr !== null ? p.rateLhr.toFixed(0) + " L/h" : "—"}</td>
          <td>${ignCell}</td>
          <td>${stCell}</td>
          <td class="num mono">${p.speedKph !== null ? p.speedKph.toFixed(1) : "—"}</td>
          <td style="white-space:nowrap">${gpsCell}</td>
        </tr>`;

      if (!isExp) return row;
      const jsonObj = {
        caseId: inc.caseId,
        assetId: inc.assetId,
        vehicle: inc.vehicle,
        imei: inc.imei || null,
        ...p,
      };
      return (
        row +
        `<tr class="pkt-json-row"><td colspan="11"><pre class="pkt-json-pre">${_dfEsc(JSON.stringify(jsonObj, null, 2))}</pre></td></tr>`
      );
    })
    .join("");
}

// ----------------------------------------------------------------------------
// Level 4: Case Closure, Sister Jump, Map Replay, CSV & Printable PDF Dossier
// ----------------------------------------------------------------------------
function selectDfDraftStatus(st, btn) {
  DF_STATE.draftStatus = st;
  if (btn) {
    btn.parentElement.querySelectorAll(".filter-chip").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
  }
}

async function saveDrainCaseVerdict() {
  const data = DF_STATE.forensicData;
  if (!data) return;
  const inc = data.incident;
  const notes = (document.getElementById("df-case-notes")?.value || "").trim();

  try {
    const res = await (window.cortexFetch || fetch)("/api/cortex/drain-cases", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        caseKey: inc.caseKey,
        assetId: inc.assetId,
        assetName: inc.vehicle,
        startTime: inc.startTime,
        volumeL: inc.volumeL,
        status: DF_STATE.draftStatus,
        notes,
      }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const out = await res.json();
    data.caseStatus = out.review.status;
    data.caseReview = out.review;

    const qItem = DF_STATE.incidents.find((x) => x.caseKey === inc.caseKey);
    if (qItem) {
      qItem.caseStatus = out.review.status;
      qItem.caseReview = out.review;
    }
    if (DF_STATE.summary) {
      DF_STATE.summary.unreviewedCount = DF_STATE.incidents.filter((x) => x.caseStatus === "PENDING").length;
      DF_STATE.summary.confirmedTheftCount = DF_STATE.incidents.filter((x) => x.caseStatus === "CONFIRMED_THEFT").length;
    }
    renderDrainQueueKpis();
    renderDrainQueueList();
    const pill = document.getElementById("df-case-status-pill");
    const meta = CASE_STATUS_META[out.review.status] || CASE_STATUS_META.PENDING;
    if (pill) {
      pill.className = `badge ${meta.cls}`;
      pill.textContent = meta.label;
    }
    _dfToast(`Case verdict saved: ${meta.label}`, "success");
  } catch (err) {
    _dfToast("Failed to save case verdict: " + err.message, "error");
  }
}

async function openSisterDrain(startTime, endTime, volumeL, address) {
  const data = DF_STATE.forensicData;
  if (!data) return;
  const inc = data.incident;
  const match = DF_STATE.incidents.find(
    (x) => x.assetId === inc.assetId && x.startTime.startsWith(startTime.slice(0, 16))
  );
  if (match) {
    await selectDrainIncident(match.caseKey);
  } else {
    await loadForensicCaseDirect({
      assetId: inc.assetId,
      vehicle: inc.vehicle,
      startTime,
      endTime,
      volumeL,
      address,
    });
  }
}

async function openDrainOnFleetMap() {
  const data = DF_STATE.forensicData;
  if (!data) return;
  const inc = data.incident;
  switchView("map");
  if (typeof MAP_STATE !== "undefined") {
    MAP_STATE.dateChoice = inc.date;
    MAP_STATE.shiftChoice = inc.shift || "ALL_DAY";
    const dInp = document.getElementById("map-trip-date");
    if (dInp) dInp.value = inc.date;
  }
  if (typeof focusMapAssetByIdOrName === "function") {
    await focusMapAssetByIdOrName(inc.assetId, inc.vehicle);
  }
}

function exportDrainPacketsCsv() {
  const data = DF_STATE.forensicData;
  if (!data || !data.packets || !data.packets.length) return;
  const inc = data.incident;
  const lines = [
    "case_id,phase,seq,timestamp_ist,epoch_ms,fuel_level_l,delta_l,dt_sec,inst_rate_lhr,ignition,vehicle_status,speed_kph,latitude,longitude,altitude_m",
  ];
  data.packets.forEach((p) => {
    lines.push(
      [
        inc.caseId,
        p.phase,
        p.seq,
        p.ts,
        p.tsMs,
        p.fuelL ?? "",
        p.deltaL ?? "",
        p.dtSec ?? "",
        p.rateLhr ?? "",
        p.ign === 1 ? "ON" : p.ign === 0 ? "OFF" : "",
        p.status ?? "",
        p.speedKph ?? "",
        p.lat ?? "",
        p.lon ?? "",
        p.alt ?? "",
      ].join(",")
    );
  });
  const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${inc.caseId}_${inc.vehicle.replace(/[^a-zA-Z0-9_-]/g, "_")}_evidence.csv`;
  link.click();
  URL.revokeObjectURL(url);
  _dfToast(`Exported ${data.packets.length} forensic evidence packets CSV`, "success");
}

function _dfFmtDwell(minVal) {
  const m = Number(minVal || 0);
  if (m >= 60) {
    const h = Math.floor(m / 60);
    const rem = Math.round(m % 60);
    return rem > 0 ? `${h}h ${rem}m` : `${h}h`;
  }
  return `${m.toFixed(1)} min`;
}

function _buildPrintSatelliteMapHtml(geo, inc) {
  if (!geo || !geo.hasGps) {
    return `<div style="height:230px;border:1px solid #CBD5E1;border-radius:8px;background:#F8FAFC;display:flex;align-items:center;justify-content:center;color:#64748B;font-size:11.5px">No GPS coordinates recorded during this drain window</div>`;
  }
  const zoom = 17;
  const W = 440;
  const H = 235;
  const scale = 256 * Math.pow(2, zoom);
  const toWorld = (lat, lon) => {
    const x = ((lon + 180) / 360) * scale;
    const s = Math.sin((lat * Math.PI) / 180);
    const y = (0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI)) * scale;
    return [x, y];
  };
  const [cx, cy] = toWorld(geo.lat, geo.lon);
  const leftWorld = cx - W / 2;
  const topWorld = cy - H / 2;
  const txMin = Math.floor(leftWorld / 256);
  const txMax = Math.floor((leftWorld + W) / 256);
  const tyMin = Math.floor(topWorld / 256);
  const tyMax = Math.floor((topWorld + H) / 256);

  const tiles = [];
  for (let ty = tyMin; ty <= tyMax; ty++) {
    for (let tx = txMin; tx <= txMax; tx++) {
      const px = Math.round(tx * 256 - leftWorld);
      const py = Math.round(ty * 256 - topWorld);
      const url = `https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/${zoom}/${ty}/${tx}`;
      tiles.push(`<img src="${url}" style="position:absolute;left:${px}px;top:${py}px;width:256px;height:256px;display:block" crossorigin="anonymous" />`);
    }
  }

  const toPx = (lat, lon) => {
    const [wx, wy] = toWorld(lat, lon);
    return [+(wx - leftWorld).toFixed(1), +(wy - topWorld).toFixed(1)];
  };

  // Meters per pixel at this latitude & zoom
  const dwellR_m = Number(geo?.dwell?.radiusM || 45);
  const mPerPx = (156543.03392 * Math.cos((geo.lat * Math.PI) / 180)) / Math.pow(2, zoom);
  const dwellRpx = Math.max(12, Math.min(72, Math.round(dwellR_m / Math.max(0.2, mPerPx))));
  const scale100Px = Math.max(24, Math.min(120, Math.round(100 / Math.max(0.2, mPerPx))));

  // Geofence SVG overlays
  const gfSvgs = (geo.nearbyGeofences || [])
    .map((g) => {
      const col = g.color || "#5B5CF6";
      if (g.shape === "circle" && g.center && g.radiusM) {
        const [gx, gy] = toPx(g.center[0], g.center[1]);
        const rPx = Math.round(g.radiusM / Math.max(0.2, mPerPx));
        return `<circle cx="${gx}" cy="${gy}" r="${rPx}" fill="${col}" fill-opacity="0.14" stroke="${col}" stroke-width="1.6" stroke-dasharray="4 3" />`;
      }
      if (g.coordinates && g.coordinates.length >= 3) {
        const pts = g.coordinates.map((c) => toPx(c[0], c[1]).join(",")).join(" ");
        return `<polygon points="${pts}" fill="${col}" fill-opacity="0.14" stroke="${col}" stroke-width="1.6" />`;
      }
      return "";
    })
    .join("");

  // ±15m GPS trail polyline
  const trailPts = (geo.trailCoords || []).map((c) => toPx(c[0], c[1]).join(",")).join(" ");
  const trailSvg =
    (geo.trailCoords || []).length >= 2
      ? `<polyline points="${trailPts}" fill="none" stroke="#60A5FA" stroke-width="2.6" stroke-dasharray="5 3" stroke-linecap="round" />`
      : "";

  const pinX = W / 2;
  const pinY = H / 2;
  const locTitle = geo.geofenceName || inc.address || inc.site || "Mine Area";

  return `
    <div style="position:relative;width:100%;height:${H}px;overflow:hidden;border-radius:8px;border:1px solid #CBD5E1;background:#0B1220;-webkit-print-color-adjust:exact;print-color-adjust:exact">
      <div style="position:relative;width:${W}px;height:${H}px;margin:0 auto">
        ${tiles.join("")}
        <svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" style="position:absolute;inset:0;pointer-events:none">
          ${gfSvgs}
          ${trailSvg}
          <circle cx="${pinX}" cy="${pinY}" r="${dwellRpx}" fill="rgba(194,65,59,0.16)" stroke="#F87171" stroke-width="1.5" stroke-dasharray="4 3" />
          <circle cx="${pinX}" cy="${pinY}" r="6" fill="#C2413B" stroke="#FFFFFF" stroke-width="2" />
          <rect x="${pinX + 10}" y="${pinY - 12}" width="76" height="22" rx="5" fill="#C2413B" stroke="#FFFFFF" stroke-width="1.2" />
          <text x="${pinX + 48}" y="${pinY + 3}" text-anchor="middle" fill="#FFFFFF" font-family="ui-monospace,Consolas,monospace" font-size="11" font-weight="700">-${inc.volumeL.toFixed(1)} L</text>
        </svg>
      </div>
      <div style="position:absolute;left:8px;bottom:8px;background:rgba(15,23,42,0.82);color:#F8FAFC;padding:4px 8px;border-radius:5px;font-size:10px;line-height:1.35">
        <div style="font-weight:700">${_dfEsc(locTitle)}</div>
        <div class="mono" style="color:#CBD5E1">${geo.lat.toFixed(5)}, ${geo.lon.toFixed(5)} · ±${dwellR_m.toFixed(0)}m class dwell ring</div>
      </div>
      <div style="position:absolute;right:8px;bottom:8px;background:rgba(15,23,42,0.78);color:#F8FAFC;padding:3px 7px;border-radius:4px;font-size:9.5px;display:flex;align-items:center;gap:5px">
        <span style="display:inline-block;width:${scale100Px}px;height:2px;background:#FFFFFF"></span>
        <span>100 m</span>
      </div>
    </div>`;
}

function printDrainForensicReport() {
  const data = DF_STATE.forensicData;
  if (!data) return;
  const inc = data.incident;
  const f = data.forensics;
  const geo = data.geo;
  const cp = data.classProfile || f.classProfile || null;
  const maxClassBurn = Number(cp?.maxPhysicalBurnLhr ?? f.maxClassBurnLhr ?? 45);
  const cpLabel = cp?.classLabel || inc.assetClass || "Equipment";
  const cpStatSpd = Number(cp?.stationarySpeedKph ?? 1.5);
  const dwell = geo.dwell || null;
  const rep = data.repeatHistory || { count30d: 0, totalVolume30dL: 0 };
  const rev = data.caseReview;
  const stMeta = CASE_STATUS_META[data.caseStatus || "PENDING"] || CASE_STATUS_META.PENDING;

  let chartImg = "";
  try {
    const cv = document.getElementById("dfDropChart");
    if (cv) chartImg = cv.toDataURL("image/png");
  } catch (_) {}

  const winPkts = (data.packets || []).filter(
    (p) => p.tsMs >= inc.startMs - 5 * 60_000 && p.tsMs <= inc.endMs + 5 * 60_000
  );
  const clientTag = window.CORTEX_CLIENT_TAG || "FLEET";
  const genIst = new Date().toLocaleString("en-IN", { timeZone: "Asia/Kolkata", hour12: false }) + " IST";
  const satMapHtml = _buildPrintSatelliteMapHtml(geo, inc);

  const ignLabel =
    f.ignStateDuring === "OFF"
      ? "Engine OFF (IGN 0)"
      : f.ignStateDuring === "ON"
        ? "Engine ON (IGN 1)"
        : f.statusDuring === "N"
          ? "Parked / Inactive (Status N)"
          : f.statusDuring === "A"
            ? "Status A · IGN Not Reported"
            : "Not Reported";

  const moveLabel =
    f.avgSpeedKph !== null && f.avgSpeedKph <= cpStatSpd
      ? `Stationary (${f.avgSpeedKph.toFixed(1)} km/h ≤ ${cpStatSpd.toFixed(1)} km/h${dwell ? `, ${dwell.maxDispDuringM} m drift` : ""})`
      : f.avgSpeedKph !== null
        ? `Moving (${f.avgSpeedKph.toFixed(1)} km/h avg, max ${(f.maxSpeedKph ?? f.avgSpeedKph).toFixed(1)} km/h)`
        : "No GPS speed";

  const dwellBoxHtml = dwell
    ? `
      <div class="dwell-card">
        <div class="dwell-head">
          <div class="k">Stationary Dwell &amp; Non-Operating Proof</div>
          <span class="dwell-pill ${dwell.isStationary ? "red" : "amber"}">${dwell.isStationary ? "ZERO TRAVEL DURING DRAIN" : "MOVEMENT DETECTED"}</span>
        </div>
        <div class="dwell-grid">
          <div class="d-stat">
            <div class="k">Stayed At This Point</div>
            <div class="dv">${_dfFmtDwell(dwell.totalMin)}</div>
            <div class="ds mono">${dwell.startTs.slice(11, 16)} → ${dwell.endTs.slice(11, 16)} IST</div>
          </div>
          <div class="d-stat">
            <div class="k">Before / During / After</div>
            <div class="dv mono" style="font-size:12px">${_dfFmtDwell(dwell.beforeMin)} · ${_dfFmtDwell(dwell.duringMin)} · ${_dfFmtDwell(dwell.afterMin)}</div>
            <div class="ds">Within ${dwell.radiusM} m radius</div>
          </div>
          <div class="d-stat">
            <div class="k">Vehicle Movement</div>
            <div class="dv" style="font-size:12px">${_dfEsc(moveLabel)}</div>
            <div class="ds">GPS snapped ±${geo.gpsLagSec ?? 0}s</div>
          </div>
          <div class="d-stat">
            <div class="k">Equipment Power / Engine</div>
            <div class="dv" style="font-size:12px">${_dfEsc(ignLabel)}</div>
            <div class="ds">Fuel drop rate: ${f.drainRateLhr.toFixed(0)} L/hr</div>
          </div>
        </div>
        <div class="dwell-note">${_dfEsc(dwell.narrative)}</div>
        <div style="margin-top:6px;font-size:10px;color:#475569;display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <span><strong>Geofence:</strong> ${_dfEsc(geo.geofenceName || "Outside Mapped Geofence")}</span>
          <span class="mono">https://maps.google.com/?q=${geo.lat.toFixed(5)},${geo.lon.toFixed(5)}</span>
        </div>
      </div>`
    : `
      <div class="dwell-card">
        <div class="k">Movement &amp; Engine State During Drain</div>
        <div style="margin-top:8px;font-size:11.5px;color:#334155">
          <div><strong>Movement:</strong> ${_dfEsc(moveLabel)}</div>
          <div style="margin-top:4px"><strong>Engine / Ignition:</strong> ${_dfEsc(ignLabel)}</div>
          <div style="margin-top:4px"><strong>Fuel Drop Rate:</strong> ${f.drainRateLhr.toFixed(0)} L/hr over ${_dfFmtDur(f.durationSec)} (${_dfEsc(cpLabel)} max normal burn ~${maxClassBurn.toFixed(0)} L/hr)</div>
        </div>
      </div>`;

  const w = window.open("", "_blank", "width=1020,height=820");
  if (!w) {
    _dfToast("Popup blocked — please allow popups to print the PDF dossier.", "warning");
    return;
  }
  w.document.write(`<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8" />
  <title>${_dfEsc(inc.caseId)} — Cortex-F Drain Forensic Report</title>
  <style>
    * { box-sizing: border-box; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
    body { font-family: 'Inter', -apple-system, Segoe UI, sans-serif; color: #0F172A; margin: 22px 26px; font-size: 11.5px; line-height: 1.45; }
    .hdr { display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 2px solid #0F172A; padding-bottom: 10px; margin-bottom: 12px; }
    .brand { font-size: 18px; font-weight: 800; letter-spacing: -0.02em; }
    .sub { font-size: 10px; text-transform: uppercase; letter-spacing: 0.08em; color: #64748B; font-weight: 600; margin-top: 2px; }
    .grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-bottom: 12px; }
    .box { border: 1px solid #CBD5E1; border-radius: 7px; padding: 8px 10px; background: #F8FAFC; }
    .k { font-size: 9px; text-transform: uppercase; color: #64748B; font-weight: 700; letter-spacing: 0.04em; }
    .v { font-size: 13.5px; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }
    .verdict { border: 1px solid #CBD5E1; border-left: 4px solid #C2413B; background: #FFF8F8; border-radius: 8px; padding: 10px 14px; margin-bottom: 12px; }
    .verdict.slosh { border-left-color: #D97706; background: #FFFBF2; }
    .verdict ul { margin: 5px 0 0 18px; padding: 0; }
    .geo-row { display: grid; grid-template-columns: 1.05fr 1fr; gap: 12px; margin-bottom: 12px; align-items: stretch; }
    .dwell-card { border: 1px solid #CBD5E1; border-radius: 8px; padding: 10px 12px; background: #F8FAFC; display: flex; flex-direction: column; justify-content: space-between; }
    .dwell-head { display: flex; justify-content: space-between; align-items: center; gap: 6px; margin-bottom: 8px; }
    .dwell-pill { font-size: 9px; font-weight: 700; padding: 2px 7px; border-radius: 999px; letter-spacing: 0.03em; }
    .dwell-pill.red { background: #FEE2E2; color: #B91C1C; }
    .dwell-pill.amber { background: #FEF3C7; color: #B45309; }
    .dwell-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 7px; margin-bottom: 8px; }
    .d-stat { background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 6px; padding: 6px 8px; }
    .dv { font-size: 13.5px; font-weight: 700; color: #0F172A; margin-top: 2px; }
    .ds { font-size: 9.5px; color: #64748B; margin-top: 1px; }
    .dwell-note { background: #FFFFFF; border-left: 3px solid #C2413B; border-radius: 5px; padding: 7px 9px; font-size: 10.8px; color: #1E293B; line-height: 1.45; }
    .sec-title { font-weight: 700; font-size: 11.5px; color: #0F172A; margin: 0 0 6px 0; }
    .chart-img { width: 100%; border: 1px solid #E2E8F0; border-radius: 8px; margin-bottom: 12px; }
    table { width: 100%; border-collapse: collapse; font-size: 10px; margin-bottom: 14px; }
    th, td { border: 1px solid #E2E8F0; padding: 4px 6px; text-align: left; font-variant-numeric: tabular-nums; }
    th { background: #F1F5F9; font-weight: 700; text-transform: uppercase; font-size: 9px; }
    tr.drn { background: #FEF2F2; font-weight: 700; }
    .mono { font-family: ui-monospace, Consolas, monospace; }
    .sign { display: grid; grid-template-columns: repeat(3, 1fr); gap: 22px; margin-top: 22px; padding-top: 10px; border-top: 1px solid #CBD5E1; }
    .sign-line { border-top: 1px solid #475569; margin-top: 32px; padding-top: 4px; font-size: 10px; color: #475569; }
    @media print { body { margin: 10px; } .no-print { display: none; } .geo-row, .verdict, .sign { break-inside: avoid; } }
  </style>
</head>
<body>
  <div class="no-print" style="margin-bottom:10px;display:flex;justify-content:space-between;align-items:center">
    <span style="font-size:11px;color:#64748B">Tip: Enable <strong>Background graphics</strong> in Print dialog for satellite map &amp; highlight tint.</span>
    <button onclick="window.print()" style="padding:7px 14px;background:#5B5CF6;color:#fff;border:none;border-radius:6px;font-weight:600;cursor:pointer">Print / Save as PDF</button>
  </div>
  <div class="hdr">
    <div>
      <div class="brand">Cortex-F | Fuel Drain Forensic Dossier</div>
      <div class="sub">POWERED BY COGNECTO · ${_dfEsc(clientTag)} · GENERATED ${_dfEsc(genIst)}</div>
    </div>
    <div style="text-align:right">
      <div class="mono" style="font-size:13px;font-weight:700">${_dfEsc(inc.caseId)}</div>
      <div style="font-size:11px;color:#475569">Review Status: <strong>${_dfEsc(stMeta.label)}</strong></div>
    </div>
  </div>

  <div class="grid">
    <div class="box"><div class="k">Equipment &amp; Site</div><div class="v">${_dfEsc(inc.vehicle)}</div><div>${_dfEsc(inc.site)} · ${_dfEsc(inc.assetClass)}</div></div>
    <div class="box"><div class="k">Exact Time &amp; Shift (IST)</div><div class="v mono">${_dfEsc(inc.date)}</div><div class="mono">${_dfEsc(inc.startTime.slice(11))} → ${_dfEsc(inc.endTime.slice(11))} (${inc.shift})</div></div>
    <div class="box"><div class="k">Fuel Lost &amp; Financial Impact</div><div class="v" style="color:#C2413B">-${inc.volumeL.toFixed(1)} L (${_dfFmtInr(inc.volumeL)})</div><div>Rate: ${f.drainRateLhr.toFixed(0)} L/hr · ${_dfFmtDur(f.durationSec)}</div></div>
    <div class="box"><div class="k">Location &amp; Coordinates</div><div class="v" style="font-size:12.5px">${_dfEsc(geo.geofenceName || inc.address || inc.site || "Outside Mapped Geofence")}</div><div class="mono" style="font-size:10.5px;color:#475569">${geo.hasGps ? `${geo.lat.toFixed(5)}, ${geo.lon.toFixed(5)}` : "No GPS"}</div></div>
  </div>

  <div class="verdict ${f.verdict === "LIKELY_SLOSH_OR_TILT" ? "slosh" : ""}">
    <strong>Automated Forensic Verdict: ${_dfEsc(f.verdictLabel)} (${f.confidencePct}% confidence)</strong>
    · Before: <strong>${f.preBaselineL ?? "—"} L</strong> → Immediate: <strong>${f.postImmediateL ?? "—"} L</strong> → Post-30m Settled: <strong>${f.postSettledL ?? "—"} L</strong>
    · 30-Day Repeat Count on Machine: <strong>${rep.count30d} drains (${rep.totalVolume30dL.toFixed(1)} L)</strong>
    ${cp ? `<div style="margin-top:4px;font-size:10.2px;color:#475569"><strong>Applied Class Profile (${_dfEsc(cpLabel)}):</strong> Trigger ≥${Number(cp.drainMinVolumeL).toFixed(0)} L @ ≥${Number(cp.drainMinRateLhr).toFixed(0)} L/hr · Max Burn ~${maxClassBurn.toFixed(0)} L/hr · Stationary ≤${cpStatSpd.toFixed(1)} km/h · Dwell ±${Number(cp.dwellRadiusM).toFixed(0)} m · Work Move ≥${Number(cp.activeMoveDistM).toFixed(0)} m</div>` : ""}
    <ul>${(f.reasons || []).map((r) => `<li>${_dfEsc(r)}</li>`).join("")}</ul>
  </div>

  <div class="sec-title">Exact Satellite Location, Dwell Duration &amp; Zero-Movement Proof</div>
  <div class="geo-row">
    ${satMapHtml}
    ${dwellBoxHtml}
  </div>

  ${chartImg ? `<div class="sec-title">Zoomed ±30 Min Raw Fuel Drop Curve</div><img class="chart-img" src="${chartImg}" alt="Zoomed ±30m Fuel Drop Curve" />` : ""}

  <div class="sec-title">Exact Raw Sensor Packet Log (±5 Min Around Drain · Highlighted Rows = Drain Window)</div>
  <table>
    <thead><tr><th>Phase</th><th>Seq</th><th>Timestamp (IST)</th><th>Epoch ms</th><th>Fuel (L)</th><th>Δ Fuel</th><th>Rate L/h</th><th>Ign</th><th>Status</th><th>Speed</th><th>GPS</th></tr></thead>
    <tbody>
      ${winPkts
        .map(
          (p) => `<tr class="${p.phase === "drain" ? "drn" : ""}">
            <td>${p.phase.toUpperCase()}</td>
            <td class="mono">#${p.seq}</td>
            <td class="mono">${p.ts}</td>
            <td class="mono">${p.tsMs}</td>
            <td class="mono">${p.fuelL.toFixed(2)}</td>
            <td class="mono">${p.deltaL >= 0 ? "+" : ""}${p.deltaL.toFixed(2)}</td>
            <td class="mono">${p.rateLhr !== null ? p.rateLhr.toFixed(0) : "—"}</td>
            <td>${p.ign === 1 ? "ON" : p.ign === 0 ? "OFF" : "—"}</td>
            <td>${p.status || "—"}</td>
            <td class="mono">${p.speedKph !== null ? p.speedKph.toFixed(1) : "—"}</td>
            <td class="mono">${p.lat != null ? `${p.lat.toFixed(5)}, ${p.lon.toFixed(5)}` : "—"}</td>
          </tr>`
        )
        .join("")}
    </tbody>
  </table>

  <div class="box" style="margin-bottom:10px">
    <div class="k">Supervisor Review &amp; Notes</div>
    <div style="margin-top:4px"><strong>Status:</strong> ${_dfEsc(stMeta.label)} ${rev ? `· Reviewed by ${_dfEsc(rev.reviewedBy)} (${_dfEsc(rev.reviewedAtIst)})` : ""}</div>
    <div style="margin-top:4px"><strong>Notes:</strong> ${_dfEsc(rev?.notes || "—")}</div>
  </div>

  <div class="sign">
    <div class="sign-line">Investigating Supervisor / Date</div>
    <div class="sign-line">Site / Fleet Manager Sign-Off</div>
    <div class="sign-line">Security Officer Sign-Off</div>
  </div>
</body>
</html>`);
  w.document.close();
}
