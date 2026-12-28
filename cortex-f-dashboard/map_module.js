/* ============================================================================
   Cortex-F | Live Fleet Map, Geofence Studio & Tipper Shift Trip Analytics
   100% Live WCL Cognecto Beta APIs via FastAPI (/api/cortex/map-fleet,
   /api/cortex/map-trips, /api/cortex/map-geofences)
   ============================================================================ */

const MAP_STATE = {
  initialized: false,
  loading: false,
  map: null,
  baseLayers: {},
  activeBase: "satellite",
  layers: {
    assets: null,
    geofences: null,
    route: null,
    tripHighlight: null,
    stops: null,
    refuels: null,
    drawPreview: null,
    playback: null,
  },
  layerVis: {
    assets: true,
    geofences: true,
    route: true,
    stops: true,
    refuels: true,
  },
  fleetData: null,
  assets: [],
  geofences: [],
  refuelOverview: [],
  // Tree state
  treeSearch: "",
  treeQuickFilter: "GPS", // ALL | GPS | MOVING | TIPPER
  collapsedSites: new Set(),
  expandedClasses: new Set(),
  hiddenSites: new Set(),
  hiddenClasses: new Set(),
  // Selected asset & shift trips state
  selectedAssetId: null,
  shiftChoice: "ALL_DAY", // ALL_DAY (full-day AI discovery default!) | PREVIOUS | CURRENT | S1 | S2 | S3
  dateChoice: "",
  tripData: null,
  repoData: null,
  activeTripNo: null,
  activeRightTab: "trips", // trips | insights | repo | config | geofences
  // Tipper Trip Configurator settings
  cfg: {
    loadZoneIds: new Set(),
    dumpZoneIds: new Set(),
    minStopMin: 2.0,
    slowSpeedKph: 8.0,
    minTripDistM: 250,
  },
  // Geofence drawing state
  draw: {
    active: false,
    shape: "circle", // circle | polygon
    role: "LOAD_ZONE",
    radiusM: 150,
    name: "",
    center: null,
    polyPts: [],
  },
  // Playback animation state
  pb: {
    playing: false,
    idx: 0,
    speed: 3,
    timer: null,
    marker: null,
  },
  assetMarkers: {},
};

const ZONE_ROLE_META = {
  LOAD_ZONE: { label: "Load Zone", color: "#5B5CF6", badge: "badge-indigo" },
  DUMP_ZONE: { label: "Dump Zone", color: "#F59E0B", badge: "badge-warning" },
  REFUEL_BAY: { label: "Refuel Bay", color: "#10B981", badge: "badge-positive" },
  WEIGHBRIDGE: { label: "Weighbridge", color: "#06B6D4", badge: "badge-teal" },
  PIT_BOUNDARY: { label: "Pit Boundary", color: "#EF4444", badge: "badge-negative" },
};

const SPEED_COLORS = {
  slow: "#EF4444",
  moderate: "#F59E0B",
  optimal: "#10B981",
  fast: "#8B5CF6",
};

// Crisp, immediately recognizable custom SVG icons matching equipment names/classes
function getEquipSvg(category, color = "#FFFFFF", size = 18) {
  const s = size;
  switch (category) {
    case "tipper":
      return `<svg width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="${color}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
        <path d="M2 14V7l11 2v5H2z" fill="${color}" fill-opacity="0.24"/>
        <path d="M13 10h5l3 3v3h-8v-6z"/>
        <circle cx="6.5" cy="17.5" r="2.2" fill="${color}"/>
        <circle cx="17.5" cy="17.5" r="2.2" fill="${color}"/>
        <path d="M2 14h19"/>
      </svg>`;
    case "excavator":
      return `<svg width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="${color}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
        <rect x="3" y="16" width="13" height="3.5" rx="1.7" fill="${color}" fill-opacity="0.25"/>
        <path d="M5 16v-4h7v4"/>
        <path d="M12 12l4-6 4 3-1.5 4.5-2.5-1"/>
      </svg>`;
    case "drill":
      return `<svg width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="${color}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
        <path d="M16 3v14"/>
        <path d="M14 5h4M14 9h4M16 17l-1.5 3.5h3L16 17z"/>
        <rect x="4" y="13" width="10" height="5" rx="1.2" fill="${color}" fill-opacity="0.25"/>
        <path d="M3 19.5h12"/>
      </svg>`;
    case "dozer":
      return `<svg width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="${color}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
        <rect x="3" y="15" width="12" height="4" rx="2" fill="${color}" fill-opacity="0.25"/>
        <path d="M5 15v-5h7l2 5"/>
        <path d="M15 16h4l2-6-1.5-1"/>
      </svg>`;
    case "grader":
      return `<svg width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="${color}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
        <path d="M3 14h15l3 2"/>
        <path d="M5 14V9h5v5"/>
        <path d="M11 14l2 4h3l-1-4" fill="${color}" fill-opacity="0.25"/>
        <circle cx="5.5" cy="17.5" r="2"/>
        <circle cx="19" cy="17.5" r="2"/>
      </svg>`;
    case "tanker":
      return `<svg width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="${color}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
        <rect x="2.5" y="8" width="12" height="7" rx="3.2" fill="${color}" fill-opacity="0.25"/>
        <path d="M14.5 10h4.5l2.5 3v2h-7"/>
        <circle cx="6.5" cy="17.5" r="2"/>
        <circle cx="18" cy="17.5" r="2"/>
      </svg>`;
    case "crane":
      return `<svg width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="${color}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
        <path d="M4 17h12v-4H4z" fill="${color}" fill-opacity="0.25"/>
        <path d="M8 13L19 4v7"/>
        <path d="M19 11a1.5 1.5 0 1 1-1.5 1.5"/>
        <circle cx="6.5" cy="19" r="1.6"/>
        <circle cx="13.5" cy="19" r="1.6"/>
      </svg>`;
    case "loader":
      return `<svg width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="${color}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
        <path d="M4 15V9h8v6H4z" fill="${color}" fill-opacity="0.25"/>
        <path d="M12 12l5-2 3 4-4 1"/>
        <circle cx="6.5" cy="17.5" r="2"/>
        <circle cx="13.5" cy="17.5" r="2"/>
      </svg>`;
    default:
      return `<svg width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="${color}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
        <rect x="4" y="8" width="16" height="8" rx="2" fill="${color}" fill-opacity="0.25"/>
        <circle cx="7.5" cy="18" r="1.8"/>
        <circle cx="16.5" cy="18" r="1.8"/>
      </svg>`;
  }
}

function getEquipBgColor(a) {
  if (a.isMoving) return "#10B981";
  if (a.status === "ACTIVE") return "#5B5CF6";
  if (a.reportedToday) return "#4F7FF0";
  if (a.hasGps) return "#64748B";
  return "#94A3B8";
}

function fmtMins(m) {
  const n = Number(m || 0);
  if (n < 60) return `${n.toFixed(1)}m`;
  const h = Math.floor(n / 60);
  const rem = Math.round(n % 60);
  return `${h}h ${rem}m`;
}

// ----------------------------------------------------------------------------
// Initialize Map Page
// ----------------------------------------------------------------------------
async function initMapView() {
  if (!MAP_STATE.initialized) {
    MAP_STATE.initialized = true;
    const mapEl = document.getElementById("cortex-leaflet-map");
    if (!mapEl || typeof L === "undefined") return;

    const map = L.map("cortex-leaflet-map", {
      center: [20.002, 79.075],
      zoom: 15,
      maxZoom: 20,
      zoomControl: false,
      attributionControl: false,
    });
    L.control.zoom({ position: "bottomright" }).addTo(map);
    L.control.scale({ position: "bottomright", imperial: false }).addTo(map);

    // Basemaps: Satellite (Esri World Imagery + labels), Map (Carto Light/Dark), Terrain
    const satTiles = L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
      { maxNativeZoom: 19, maxZoom: 20, attribution: "Esri World Imagery" }
    );
    const satLabels = L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
      { maxNativeZoom: 19, maxZoom: 20, opacity: 0.78 }
    );
    const satGroup = L.layerGroup([satTiles, satLabels]);

    const streetLight = L.tileLayer(
      "https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png",
      { maxNativeZoom: 19, maxZoom: 20, subdomains: "abcd" }
    );
    const streetDark = L.tileLayer(
      "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png",
      { maxNativeZoom: 19, maxZoom: 20, subdomains: "abcd" }
    );
    const topo = L.tileLayer(
      "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
      { maxNativeZoom: 17, maxZoom: 20 }
    );

    MAP_STATE.baseLayers = {
      satellite: satGroup,
      mapLight: streetLight,
      mapDark: streetDark,
      terrain: topo,
    };
    satGroup.addTo(map);

    MAP_STATE.layers.geofences = L.layerGroup().addTo(map);
    MAP_STATE.layers.route = L.layerGroup().addTo(map);
    MAP_STATE.layers.tripHighlight = L.layerGroup().addTo(map);
    MAP_STATE.layers.stops = L.layerGroup().addTo(map);
    MAP_STATE.layers.refuels = L.layerGroup().addTo(map);
    MAP_STATE.layers.assets = L.layerGroup().addTo(map);
    MAP_STATE.layers.drawPreview = L.layerGroup().addTo(map);
    MAP_STATE.layers.playback = L.layerGroup().addTo(map);

    map.on("click", onMapClick);
    map.on("dblclick", onMapDblClick);
    MAP_STATE.map = map;
  }

  setTimeout(() => {
    if (MAP_STATE.map) MAP_STATE.map.invalidateSize();
  }, 120);

  if (!MAP_STATE.fleetData) {
    await refreshMapFleet(false);
    fitFleetBounds();
  }
}

async function focusMapAssetByIdOrName(assetId, assetName) {
  await initMapView();
  const nmKey = (assetName || "").trim().toUpperCase();
  const found = (MAP_STATE.assets || []).find(
    (a) => (assetId != null && a.id === assetId) || (nmKey && (a.name || "").trim().toUpperCase() === nmKey)
  );
  if (found) {
    // Expand its site & class in the tree so it's visible and highlighted
    MAP_STATE.collapsedSites.delete(found.site);
    MAP_STATE.collapsedClasses.delete(`${found.site}||${found.assetClass}`);
    await selectMapAsset(found.id, true);
  }
}

function syncMapThemeBasemap() {
  if (!MAP_STATE.map || MAP_STATE.activeBase !== "map") return;
  setMapBasemap("map");
}

function setMapBasemap(mode, btn) {
  if (!MAP_STATE.map) return;
  MAP_STATE.activeBase = mode;
  Object.values(MAP_STATE.baseLayers).forEach((ly) => {
    if (MAP_STATE.map.hasLayer(ly)) MAP_STATE.map.removeLayer(ly);
  });
  const isDark = document.body.classList.contains("cx-scope-dark");
  if (mode === "satellite") MAP_STATE.baseLayers.satellite.addTo(MAP_STATE.map);
  else if (mode === "terrain") MAP_STATE.baseLayers.terrain.addTo(MAP_STATE.map);
  else (isDark ? MAP_STATE.baseLayers.mapDark : MAP_STATE.baseLayers.mapLight).addTo(MAP_STATE.map);

  document.querySelectorAll("#map-base-switcher .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.base === mode);
  });
}

function toggleMapLayer(name, btn) {
  const cur = !MAP_STATE.layerVis[name];
  MAP_STATE.layerVis[name] = cur;
  if (btn) btn.classList.toggle("active", cur);
  const ly = MAP_STATE.layers[name];
  if (ly && MAP_STATE.map) {
    if (cur) ly.addTo(MAP_STATE.map);
    else MAP_STATE.map.removeLayer(ly);
  }
}

// ----------------------------------------------------------------------------
// Fetch Live WCL Fleet Map Feed
// ----------------------------------------------------------------------------
async function refreshMapFleet(autoPickTipper = false) {
  const statusEl = document.getElementById("map-live-status");
  if (statusEl) statusEl.textContent = "Syncing live GPS...";
  try {
    const res = await (window.cortexFetch || fetch)("/api/cortex/map-fleet");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    MAP_STATE.fleetData = data;
    MAP_STATE.assets = data.assets || [];
    MAP_STATE.geofences = data.geofences || [];
    MAP_STATE.refuelOverview = data.refuelOverview || [];

    if (!MAP_STATE.dateChoice && data.todayDate) {
      MAP_STATE.dateChoice = data.todayDate;
      const dInput = document.getElementById("map-trip-date");
      if (dInput) dInput.value = data.todayDate;
    }

    // Update top KPI pills & nav badge
    const s = data.summary || {};
    const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
    setTxt("mf-stat-moving", s.movingNow ?? 0);
    setTxt("mf-stat-gps", `${s.withGps ?? 0}/${s.totalAssets ?? 0}`);
    setTxt("mf-stat-tippers", s.tippersWithGps ?? 0);
    setTxt("mf-stat-gf", s.geofenceCount ?? 0);
    setTxt("nav-map-cnt", s.movingNow ?? s.withGps ?? 0);
    if (statusEl) statusEl.textContent = `Live · ${data.generatedAtIst || ""}`;

    // Update Prev/Curr shift pill labels
    const prevBtn = document.getElementById("shift-btn-PREVIOUS");
    const currBtn = document.getElementById("shift-btn-CURRENT");
    if (prevBtn && data.previousShift) prevBtn.textContent = `Prev (${data.previousShift.id})`;
    if (currBtn && data.currentShift) currBtn.textContent = `Live (${data.currentShift.id})`;

    populateTipperQuickSelect();
    renderAssetTree();
    renderMapGeofences();
    renderMapAssets();
    renderGeofenceManager();
    renderConfigZoneChips();

    if (autoPickTipper) {
      fitFleetBounds();
      // Auto-pick the most active Tipper reporting today so the map opens with rich live trip insights!
      const tippers = MAP_STATE.assets
        .filter((a) => a.isTipper && a.hasGps)
        .sort((a, b) => {
          const score = (x) => (x.reportedToday ? 1000 : 0) + (x.isMoving ? 500 : 0) + (x.recentRefuels * 50) + (x.speed || 0);
          return score(b) - score(a);
        });
      // Prefer BEML-DUMPER-60714 or BEML-DUMPER-60446 if active today (proven rich shifts), else top tipper
      const preferred = tippers.find((t) => t.id === 19074 || t.id === 19080) || tippers[0];
      if (preferred) {
        selectMapAsset(preferred.id, false);
      }
    }
  } catch (err) {
    if (statusEl) statusEl.textContent = `Sync error: ${err.message}`;
  }
}

function fitFleetBounds() {
  if (!MAP_STATE.map) return;
  const vis = MAP_STATE.assets.filter((a) => a.hasGps && isAssetVisibleInTree(a));
  if (!vis.length) return;

  // Focus closely on the primary active mine cluster (rejecting far-away satellite sites > 6 km from median)
  // so the user immediately sees real open-cast mine benches & haul roads in high detail!
  const lats = vis.map((a) => a.lat).sort((x, y) => x - y);
  const lons = vis.map((a) => a.lon).sort((x, y) => x - y);
  const medLat = lats[Math.floor(lats.length / 2)];
  const medLon = lons[Math.floor(lons.length / 2)];
  const core = vis.filter((a) => Math.abs(a.lat - medLat) <= 0.045 && Math.abs(a.lon - medLon) <= 0.045);
  const target = core.length >= 3 ? core : vis;

  const pts = target.map((a) => [a.lat, a.lon]);
  MAP_STATE.map.fitBounds(L.latLngBounds(pts).pad(0.06), { maxZoom: 17 });
  if (MAP_STATE.map.getZoom() < 14) {
    MAP_STATE.map.setView([medLat, medLon], 15, { animate: false });
  }
}

// ----------------------------------------------------------------------------
// 3-Level Collapsible Asset Tree: Site -> Asset Class -> Asset
// ----------------------------------------------------------------------------
function isAssetVisibleInTree(a) {
  if (MAP_STATE.hiddenSites.has(a.site)) return false;
  if (MAP_STATE.hiddenClasses.has(`${a.site}::${a.assetClass}`)) return false;
  const q = MAP_STATE.treeSearch.trim().toLowerCase();
  if (q && !`${a.name} ${a.site} ${a.assetClass}`.toLowerCase().includes(q)) return false;
  if (MAP_STATE.treeQuickFilter === "GPS" && !a.hasGps) return false;
  if (MAP_STATE.treeQuickFilter === "MOVING" && !a.isMoving) return false;
  if (MAP_STATE.treeQuickFilter === "TIPPER" && !a.isTipper) return false;
  return true;
}

function setTreeQuickFilter(mode, btn) {
  MAP_STATE.treeQuickFilter = mode;
  document.querySelectorAll("#map-tree-pills .noc-mini-pill").forEach((b) => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  renderAssetTree();
  renderMapAssets();
}

function onTreeSearchInput(val) {
  MAP_STATE.treeSearch = val || "";
  renderAssetTree();
  renderMapAssets();
}

function toggleSiteCollapse(site) {
  if (MAP_STATE.collapsedSites.has(site)) MAP_STATE.collapsedSites.delete(site);
  else MAP_STATE.collapsedSites.add(site);
  renderAssetTree();
}

function toggleClassCollapse(key) {
  if (MAP_STATE.expandedClasses.has(key)) MAP_STATE.expandedClasses.delete(key);
  else MAP_STATE.expandedClasses.add(key);
  renderAssetTree();
}

function toggleSiteCheck(site, ev) {
  ev.stopPropagation();
  if (MAP_STATE.hiddenSites.has(site)) MAP_STATE.hiddenSites.delete(site);
  else MAP_STATE.hiddenSites.add(site);
  renderAssetTree();
  renderMapAssets();
}

function toggleClassCheck(key, ev) {
  ev.stopPropagation();
  if (MAP_STATE.hiddenClasses.has(key)) MAP_STATE.hiddenClasses.delete(key);
  else MAP_STATE.hiddenClasses.add(key);
  renderAssetTree();
  renderMapAssets();
}

function zoomToSite(site, ev) {
  ev.stopPropagation();
  const pts = MAP_STATE.assets.filter((a) => a.site === site && a.hasGps).map((a) => [a.lat, a.lon]);
  if (pts.length && MAP_STATE.map) {
    MAP_STATE.map.fitBounds(L.latLngBounds(pts).pad(0.08), { maxZoom: 17 });
  }
}

function renderAssetTree() {
  const wrap = document.getElementById("map-asset-tree");
  if (!wrap) return;

  const q = MAP_STATE.treeSearch.trim().toLowerCase();
  const filtered = MAP_STATE.assets.filter((a) => {
    if (q && !`${a.name} ${a.site} ${a.assetClass}`.toLowerCase().includes(q)) return false;
    if (MAP_STATE.treeQuickFilter === "GPS" && !a.hasGps) return false;
    if (MAP_STATE.treeQuickFilter === "MOVING" && !a.isMoving) return false;
    if (MAP_STATE.treeQuickFilter === "TIPPER" && !a.isTipper) return false;
    return true;
  });

  // Group: Site -> AssetClass -> Assets[]
  const siteMap = new Map();
  filtered.forEach((a) => {
    if (!siteMap.has(a.site)) siteMap.set(a.site, new Map());
    const clsMap = siteMap.get(a.site);
    if (!clsMap.has(a.assetClass)) clsMap.set(a.assetClass, []);
    clsMap.get(a.assetClass).push(a);
  });

  if (!siteMap.size) {
    wrap.innerHTML = `<div style="padding:20px;text-align:center;color:var(--cx-text-muted);font-size:12px">No assets match this filter.</div>`;
    return;
  }

  let html = "";
  const sortedSites = [...siteMap.entries()].sort((a, b) => {
    const cnt = (m) => [...m.values()].reduce((s, arr) => s + arr.length, 0);
    return cnt(b[1]) - cnt(a[1]);
  });

  sortedSites.forEach(([siteName, clsMap]) => {
    const siteAssets = [...clsMap.values()].flat();
    const movingCnt = siteAssets.filter((x) => x.isMoving).length;
    const gpsCnt = siteAssets.filter((x) => x.hasGps).length;
    const isCollapsed = MAP_STATE.collapsedSites.has(siteName) && !q;
    const isChecked = !MAP_STATE.hiddenSites.has(siteName);
    const escSite = siteName.replace(/'/g, "\\'");

    html += `
      <div class="tree-site-block">
        <div class="tree-row tree-site-row" onclick="toggleSiteCollapse('${escSite}')">
          <span class="tree-caret ${isCollapsed ? "collapsed" : ""}">▾</span>
          <input type="checkbox" class="tree-chk" ${isChecked ? "checked" : ""} onclick="toggleSiteCheck('${escSite}', event)" title="Show/hide site on map" />
          <span class="tree-site-name">${siteName}</span>
          <span class="tree-counts">
            ${movingCnt ? `<span class="tree-dot-live" title="${movingCnt} moving">${movingCnt}</span>` : ""}
            <span class="mono">${gpsCnt}/${siteAssets.length}</span>
          </span>
          <button class="tree-zoom-btn" onclick="zoomToSite('${escSite}', event)" title="Zoom to ${siteName}">⌖</button>
        </div>
        <div class="tree-children" style="display:${isCollapsed ? "none" : "block"}">
    `;

    const sortedClasses = [...clsMap.entries()].sort((a, b) => b[1].length - a[1].length);
    sortedClasses.forEach(([clsName, arr]) => {
      const ck = `${siteName}::${clsName}`;
      const escCk = ck.replace(/'/g, "\\'");
      const cCollapsed = !MAP_STATE.expandedClasses.has(ck) && !q;
      const cChecked = isChecked && !MAP_STATE.hiddenClasses.has(ck);
      const cat = arr[0]?.iconCategory || "other";
      const isTip = arr[0]?.isTipper;

      arr.sort((a, b) => (b.isMoving ? 100 : b.reportedToday ? 50 : b.hasGps ? 10 : 0) - (a.isMoving ? 100 : a.reportedToday ? 50 : a.hasGps ? 10 : 0) || a.name.localeCompare(b.name));

      html += `
        <div class="tree-class-block">
          <div class="tree-row tree-class-row" onclick="toggleClassCollapse('${escCk}')">
            <span class="tree-caret ${cCollapsed ? "collapsed" : ""}">▾</span>
            <input type="checkbox" class="tree-chk" ${cChecked ? "checked" : ""} onclick="toggleClassCheck('${escCk}', event)" />
            <span class="tree-cls-ico">${getEquipSvg(cat, isTip ? "#5B5CF6" : "currentColor", 14)}</span>
            <span class="tree-cls-name">${clsName}</span>
            ${isTip ? `<span class="tree-tip-tag">TRIPS</span>` : ""}
            <span class="tree-cls-cnt mono">${arr.length}</span>
          </div>
          <div class="tree-assets" style="display:${cCollapsed ? "none" : "block"}">
      `;

      arr.forEach((a) => {
        const isSel = a.id === MAP_STATE.selectedAssetId;
        const dotCls = a.isMoving ? "live" : a.reportedToday ? "today" : a.hasGps ? "gps" : "off";
        const rightBadge = a.isMoving
          ? `<span class="mono" style="color:var(--cx-green);font-weight:600">${a.speed > 0 ? a.speed + " km/h" : "ON"}</span>`
          : a.hasGps
          ? `<span class="mono" style="color:var(--cx-text-faint)">${a.fuelL > 0 ? Math.round(a.fuelL) + "L" : "GPS"}</span>`
          : `<span style="color:var(--cx-text-faint);font-size:10px">No GPS</span>`;
        html += `
          <div class="tree-row tree-asset-row ${isSel ? "selected" : ""} ${!a.hasGps ? "no-gps" : ""}" onclick="selectMapAsset(${a.id}, true)">
            <span class="tree-status-dot ${dotCls}"></span>
            <span class="tree-asset-name" title="${a.name} · ${a.lastTsIst}">${a.name}</span>
            <span class="tree-asset-meta">${rightBadge}</span>
          </div>
        `;
      });

      html += `</div></div>`;
    });

    html += `</div></div>`;
  });

  wrap.innerHTML = html;
}

function populateTipperQuickSelect() {
  const sel = document.getElementById("map-tipper-picker");
  if (!sel) return;
  const tippers = MAP_STATE.assets
    .filter((a) => a.isTipper && a.hasGps)
    .sort((a, b) => (b.reportedToday ? 1 : 0) - (a.reportedToday ? 1 : 0) || (b.isMoving ? 1 : 0) - (a.isMoving ? 1 : 0) || a.name.localeCompare(b.name));
  sel.innerHTML = `<option value="">Quick-pick Tipper (${tippers.length} GPS)...</option>` +
    tippers.map((t) => `<option value="${t.id}" ${t.id === MAP_STATE.selectedAssetId ? "selected" : ""}>${t.isMoving ? "🟢 " : t.reportedToday ? "🔵 " : "⚪ "}${t.name} (${t.site})</option>`).join("");
}

// ----------------------------------------------------------------------------
// Render Equipment Markers on Map (Recognizable Equipment Icons)
// ----------------------------------------------------------------------------
function renderMapAssets() {
  const ly = MAP_STATE.layers.assets;
  if (!ly) return;
  ly.clearLayers();
  MAP_STATE.assetMarkers = {};

  MAP_STATE.assets.forEach((a) => {
    if (!a.hasGps || !isAssetVisibleInTree(a)) return;
    const bg = getEquipBgColor(a);
    const isSel = a.id === MAP_STATE.selectedAssetId;
    const pulseHtml = a.isMoving ? `<span class="eq-pulse" style="border-color:${bg}"></span>` : "";
    const statLim = Number(a.stationarySpeedKph || 2.0);
    const actuallyTravelling = a.isMoving && Number(a.speed || 0) >= statLim;
    const speedTag = actuallyTravelling ? `<span class="eq-spd-tag">${Math.round(a.speed)}</span>` : "";
    const motionLbl = actuallyTravelling ? "Moving" : (a.isMoving ? "Active (Stationary)" : a.status);
    const spdSrcNote =
      a.speedSource === "gps_haversine" && Number(a.rawDeviceSpeed || 0) >= Number(a.speed || 0) + 12
        ? `<br/><span style="opacity:.68;font-size:10px">GPS-verified speed (raw ${a.rawDeviceSpeed} km/h filtered)</span>`
        : a.speedSource === "cogn_normalized"
          ? `<br/><span style="opacity:.68;font-size:10px">COGN 10× speed normalized (raw ${a.rawDeviceSpeed})</span>`
          : "";

    const icon = L.divIcon({
      className: "cortex-eq-marker",
      html: `
        <div class="eq-pin ${isSel ? "selected" : ""} ${a.isMoving ? "moving" : ""}" style="--eq-bg:${bg}">
          ${pulseHtml}
          <div class="eq-pin-body">${getEquipSvg(a.iconCategory, "#FFFFFF", 17)}</div>
          ${speedTag}
        </div>
      `,
      iconSize: [34, 34],
      iconAnchor: [17, 17],
    });

    const m = L.marker([a.lat, a.lon], { icon, zIndexOffset: isSel ? 900 : a.isMoving ? 400 : 100 });
    m.bindTooltip(
      `<div style="font-family:Inter,sans-serif;font-size:11.5px;line-height:1.35">
        <strong>${a.name}</strong><br/>
        <span style="opacity:.78">${a.assetClass} · ${a.site}</span><br/>
        <span>${a.isMoving ? "🟢 " : ""}${motionLbl} · ${a.speed} km/h${a.fuelL > 0 ? " · " + a.fuelL + " L" : ""}</span>${spdSrcNote}
      </div>`,
      { direction: "top", offset: [0, -16], opacity: 0.96 }
    );
    m.on("click", () => selectMapAsset(a.id, true));
    m.addTo(ly);
    MAP_STATE.assetMarkers[a.id] = m;
  });
}

// ----------------------------------------------------------------------------
// Render Geofences on Map & Geofence Drawer Studio
// ----------------------------------------------------------------------------
function renderMapGeofences() {
  const ly = MAP_STATE.layers.geofences;
  if (!ly) return;
  ly.clearLayers();

  const renderOne = (g, isAuto = false) => {
    const col = g.color || (ZONE_ROLE_META[g.zoneRole]?.color || "#5B5CF6");
    const style = {
      color: col,
      weight: isAuto ? 2 : 2.2,
      dashArray: isAuto ? "6 5" : g.source === "custom" ? "4 3" : null,
      fillColor: col,
      fillOpacity: isAuto ? 0.14 : 0.16,
    };
    let shapeLayer = null;
    if (g.shape === "circle" && g.center && g.center.length === 2) {
      shapeLayer = L.circle(g.center, { ...style, radius: Number(g.radiusM || 150) });
    } else if (g.coordinates && g.coordinates.length >= 3) {
      shapeLayer = L.polygon(g.coordinates, style);
    }
    if (shapeLayer) {
      const roleLbl = ZONE_ROLE_META[g.zoneRole]?.label || g.type || "Zone";
      const sizeTxt = g.shape === "circle" ? `r = ${Math.round(g.radiusM)}m` : `${g.areaHa || 0} ha`;
      shapeLayer.bindTooltip(
        `<div style="font-size:11.5px"><strong>${g.name}</strong><br/>${roleLbl} · ${sizeTxt} ${isAuto ? "(Auto-detected)" : g.source === "custom" ? "(Custom)" : "(Site Zone)"}</div>`,
        { sticky: true }
      );
      shapeLayer.addTo(ly);
    }
  };

  MAP_STATE.geofences.forEach((g) => renderOne(g, false));
  if (MAP_STATE.tripData?.autoZones?.length) {
    MAP_STATE.tripData.autoZones.forEach((az) => renderOne(az, true));
  }
}

function toggleDrawStudio(forceOpen = null) {
  const panel = document.getElementById("map-draw-studio");
  const btn = document.getElementById("btn-draw-geofence");
  const next = forceOpen !== null ? forceOpen : !MAP_STATE.draw.active;
  MAP_STATE.draw.active = next;
  if (panel) panel.style.display = next ? "block" : "none";
  if (btn) btn.classList.toggle("active", next);
  if (!next) {
    MAP_STATE.draw.center = null;
    MAP_STATE.draw.polyPts = [];
    if (MAP_STATE.layers.drawPreview) MAP_STATE.layers.drawPreview.clearLayers();
    if (MAP_STATE.map) MAP_STATE.map.getContainer().style.cursor = "";
  } else {
    if (MAP_STATE.map) MAP_STATE.map.getContainer().style.cursor = "crosshair";
    updateDrawHint();
  }
}

function setDrawShape(shape, btn) {
  MAP_STATE.draw.shape = shape;
  MAP_STATE.draw.center = null;
  MAP_STATE.draw.polyPts = [];
  if (MAP_STATE.layers.drawPreview) MAP_STATE.layers.drawPreview.clearLayers();
  document.querySelectorAll("#draw-shape-seg .seg-btn").forEach((b) => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  const cWrap = document.getElementById("draw-circle-presets");
  const pWrap = document.getElementById("draw-poly-actions");
  if (cWrap) cWrap.style.display = shape === "circle" ? "block" : "none";
  if (pWrap) pWrap.style.display = shape === "polygon" ? "flex" : "none";
  updateDrawHint();
}

function setDrawRole(role) {
  MAP_STATE.draw.role = role;
  renderDrawPreview();
}

function setDrawRadiusPreset(meters, label, roleIfEmpty) {
  MAP_STATE.draw.radiusM = meters;
  const rInp = document.getElementById("draw-radius-slider");
  const rLbl = document.getElementById("draw-radius-val");
  if (rInp) rInp.value = meters;
  if (rLbl) rLbl.textContent = `${meters} m`;
  const nmInp = document.getElementById("draw-gf-name");
  if (nmInp && !nmInp.value.trim()) nmInp.value = label;
  if (roleIfEmpty) {
    const rSel = document.getElementById("draw-gf-role");
    if (rSel) { rSel.value = roleIfEmpty; MAP_STATE.draw.role = roleIfEmpty; }
  }
  renderDrawPreview();
}

function onDrawRadiusSlide(val) {
  MAP_STATE.draw.radiusM = Number(val);
  const rLbl = document.getElementById("draw-radius-val");
  if (rLbl) rLbl.textContent = `${val} m`;
  renderDrawPreview();
}

function updateDrawHint() {
  const el = document.getElementById("draw-status-hint");
  if (!el) return;
  if (MAP_STATE.draw.shape === "circle") {
    el.textContent = MAP_STATE.draw.center
      ? `Center placed (${MAP_STATE.draw.center[0].toFixed(5)}, ${MAP_STATE.draw.center[1].toFixed(5)}) · r = ${MAP_STATE.draw.radiusM}m`
      : "Click anywhere on the map to drop the circular geofence center.";
  } else {
    el.textContent = MAP_STATE.draw.polyPts.length >= 3
      ? `${MAP_STATE.draw.polyPts.length} vertices placed — click more points or Save Geofence.`
      : `Click on the map to add polygon vertices (${MAP_STATE.draw.polyPts.length}/3 min).`;
  }
}

function onMapClick(e) {
  if (!MAP_STATE.draw.active) return;
  const pt = [Number(e.latlng.lat.toFixed(6)), Number(e.latlng.lng.toFixed(6))];
  if (MAP_STATE.draw.shape === "circle") {
    MAP_STATE.draw.center = pt;
  } else {
    MAP_STATE.draw.polyPts.push(pt);
  }
  renderDrawPreview();
  updateDrawHint();
}

function onMapDblClick(e) {
  if (!MAP_STATE.draw.active || MAP_STATE.draw.shape !== "polygon") return;
  L.DomEvent.stopPropagation(e);
}

function undoDrawPolyPoint() {
  MAP_STATE.draw.polyPts.pop();
  renderDrawPreview();
  updateDrawHint();
}

function clearDrawPreview() {
  MAP_STATE.draw.center = null;
  MAP_STATE.draw.polyPts = [];
  if (MAP_STATE.layers.drawPreview) MAP_STATE.layers.drawPreview.clearLayers();
  updateDrawHint();
}

function renderDrawPreview() {
  const ly = MAP_STATE.layers.drawPreview;
  if (!ly) return;
  ly.clearLayers();
  const col = ZONE_ROLE_META[MAP_STATE.draw.role]?.color || "#5B5CF6";

  if (MAP_STATE.draw.shape === "circle" && MAP_STATE.draw.center) {
    L.circle(MAP_STATE.draw.center, {
      radius: MAP_STATE.draw.radiusM,
      color: col,
      weight: 2.5,
      dashArray: "6 4",
      fillColor: col,
      fillOpacity: 0.24,
    }).addTo(ly);
    L.circleMarker(MAP_STATE.draw.center, { radius: 5, color: "#fff", fillColor: col, fillOpacity: 1, weight: 2 }).addTo(ly);
  } else if (MAP_STATE.draw.shape === "polygon" && MAP_STATE.draw.polyPts.length) {
    MAP_STATE.draw.polyPts.forEach((p, idx) => {
      L.circleMarker(p, { radius: idx === 0 ? 6 : 4.5, color: "#fff", fillColor: col, fillOpacity: 1, weight: 2 }).addTo(ly);
    });
    if (MAP_STATE.draw.polyPts.length >= 3) {
      L.polygon(MAP_STATE.draw.polyPts, { color: col, weight: 2.5, dashArray: "6 4", fillColor: col, fillOpacity: 0.22 }).addTo(ly);
    } else if (MAP_STATE.draw.polyPts.length === 2) {
      L.polyline(MAP_STATE.draw.polyPts, { color: col, weight: 2.5, dashArray: "6 4" }).addTo(ly);
    }
  }
}

async function saveDrawnGeofence() {
  const toast = (m, t = "info") => (typeof window.showCortexToast === "function" ? window.showCortexToast(m, t) : null);
  const nm = (document.getElementById("draw-gf-name")?.value || "").trim();
  if (!nm) { toast("Please enter a geofence name (e.g., Seam-4 Load Face).", "warning"); return; }

  const payload = {
    name: nm,
    shape: MAP_STATE.draw.shape,
    zoneRole: MAP_STATE.draw.role,
    color: ZONE_ROLE_META[MAP_STATE.draw.role]?.color || "#5B5CF6",
  };
  if (MAP_STATE.draw.shape === "circle") {
    if (!MAP_STATE.draw.center) { toast("Click on the map first to place the circle center.", "warning"); return; }
    payload.center = MAP_STATE.draw.center;
    payload.radiusM = MAP_STATE.draw.radiusM;
  } else {
    if (MAP_STATE.draw.polyPts.length < 3) { toast("Click at least 3 points on the map to form a polygon.", "warning"); return; }
    payload.coordinates = MAP_STATE.draw.polyPts;
  }

  try {
    const res = await (window.cortexFetch || fetch)("/api/cortex/map-geofences", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) throw new Error(await res.text());
    const out = await res.json();
    const gf = out.geofence;
    MAP_STATE.geofences.push(gf);
    // Automatically add new Load/Dump zone to Tipper Trip Configurator
    if (gf.zoneRole === "LOAD_ZONE") MAP_STATE.cfg.loadZoneIds.add(gf.id);
    if (gf.zoneRole === "DUMP_ZONE") MAP_STATE.cfg.dumpZoneIds.add(gf.id);

    const nmInp = document.getElementById("draw-gf-name");
    if (nmInp) nmInp.value = "";
    toggleDrawStudio(false);
    renderMapGeofences();
    renderGeofenceManager();
    renderConfigZoneChips();
    const gfCntEl = document.getElementById("mf-stat-gf");
    if (gfCntEl) gfCntEl.textContent = MAP_STATE.geofences.length;
    toast(`Geofence "${gf.name}" saved`, "success");
    if (MAP_STATE.selectedAssetId) await loadAssetShiftTrips();
  } catch (err) {
    toast("Failed to save geofence: " + err.message, "error");
  }
}

async function saveAutoZonesAsGeofences() {
  const az = MAP_STATE.tripData?.autoZones || [];
  if (!az.length) return;
  const assetNm = MAP_STATE.tripData?.asset?.name || "Tipper";
  for (const z of az) {
    const res = await (window.cortexFetch || fetch)("/api/cortex/map-geofences", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: `${z.zoneRole === "LOAD_ZONE" ? "Load" : "Dump"} · ${assetNm}`,
        shape: "circle",
        zoneRole: z.zoneRole,
        center: z.center,
        radiusM: z.radiusM || 150,
      }),
    });
    if (res.ok) {
      const out = await res.json();
      MAP_STATE.geofences.push(out.geofence);
      if (out.geofence.zoneRole === "LOAD_ZONE") MAP_STATE.cfg.loadZoneIds.add(out.geofence.id);
      if (out.geofence.zoneRole === "DUMP_ZONE") MAP_STATE.cfg.dumpZoneIds.add(out.geofence.id);
    }
  }
  renderMapGeofences();
  renderGeofenceManager();
  renderConfigZoneChips();
  await loadAssetShiftTrips();
}

async function deleteCustomGeofence(gid) {
  const res = await (window.cortexFetch || fetch)(`/api/cortex/map-geofences/${encodeURIComponent(gid)}`, { method: "DELETE" });
  if (!res.ok) return;
  MAP_STATE.geofences = MAP_STATE.geofences.filter((g) => g.id !== gid);
  MAP_STATE.cfg.loadZoneIds.delete(gid);
  MAP_STATE.cfg.dumpZoneIds.delete(gid);
  renderMapGeofences();
  renderGeofenceManager();
  renderConfigZoneChips();
  if (MAP_STATE.selectedAssetId) await loadAssetShiftTrips();
}

function zoomToGeofence(gid) {
  const g = MAP_STATE.geofences.find((x) => x.id === gid);
  if (!g || !MAP_STATE.map) return;
  if (g.shape === "circle" && g.center?.length === 2) {
    MAP_STATE.map.setView(g.center, 15);
  } else if (g.coordinates?.length) {
    MAP_STATE.map.fitBounds(L.latLngBounds(g.coordinates).pad(0.25), { maxZoom: 16 });
  }
}

// ----------------------------------------------------------------------------
// Asset Selection, Inspector Panel Toggle, Shift Trips & Speed-Colored Path
// ----------------------------------------------------------------------------
function setMapInspectorOpen(open) {
  const shell = document.getElementById("map-shell");
  if (shell) shell.classList.toggle("inspector-open", Boolean(open));
  setTimeout(() => {
    if (MAP_STATE.map) MAP_STATE.map.invalidateSize();
  }, 60);
}

function closeMapInspector() {
  stopPlayback();
  MAP_STATE.selectedAssetId = null;
  MAP_STATE.tripData = null;
  MAP_STATE.activeTripNo = null;
  if (MAP_STATE.layers.route) MAP_STATE.layers.route.clearLayers();
  if (MAP_STATE.layers.tripHighlight) MAP_STATE.layers.tripHighlight.clearLayers();
  if (MAP_STATE.layers.stops) MAP_STATE.layers.stops.clearLayers();
  if (MAP_STATE.layers.refuels) MAP_STATE.layers.refuels.clearLayers();
  const pbBar = document.getElementById("map-playback-bar");
  if (pbBar) pbBar.style.display = "none";
  setMapInspectorOpen(false);
  renderMapGeofences();
  renderAssetTree();
  renderMapAssets();
}

document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && MAP_STATE.selectedAssetId && document.getElementById("view-map")?.classList.contains("active")) {
    closeMapInspector();
  }
});

async function selectMapAsset(assetId, flyTo = true) {
  stopPlayback();
  MAP_STATE.selectedAssetId = Number(assetId);
  MAP_STATE.activeTripNo = null;
  setMapInspectorOpen(true);
  const a = MAP_STATE.assets.find((x) => x.id === MAP_STATE.selectedAssetId);
  if (a) {
    MAP_STATE.collapsedSites.delete(a.site);
    MAP_STATE.expandedClasses.add(`${a.site}::${a.assetClass}`);
  }
  renderAssetTree();
  renderMapAssets();

  const picker = document.getElementById("map-tipper-picker");
  if (picker) picker.value = a?.isTipper ? String(a.id) : "";

  if (a && a.hasGps && flyTo && MAP_STATE.map) {
    setTimeout(() => {
      if (MAP_STATE.map) MAP_STATE.map.setView([a.lat, a.lon], Math.max(MAP_STATE.map.getZoom(), 16), { animate: true });
    }, 80);
  }
  await loadAssetShiftTrips();
}

function setMapShift(shiftId, btn) {
  MAP_STATE.shiftChoice = shiftId;
  document.querySelectorAll("#map-shift-pills .noc-mini-pill").forEach((b) => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  if (MAP_STATE.selectedAssetId) loadAssetShiftTrips();
}

function onMapDateChange(val) {
  MAP_STATE.dateChoice = val;
  if (MAP_STATE.shiftChoice === "PREVIOUS" || MAP_STATE.shiftChoice === "CURRENT") {
    MAP_STATE.shiftChoice = "S1";
    document.querySelectorAll("#map-shift-pills .noc-mini-pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.shift === "S1");
    });
  }
  if (MAP_STATE.selectedAssetId) loadAssetShiftTrips();
}

function switchMapRightTab(tab, btn) {
  const curAsset = MAP_STATE.tripData?.asset || MAP_STATE.assets.find((x) => x.id === MAP_STATE.selectedAssetId);
  if (curAsset && !curAsset.isTipper && ["trips", "repo", "config"].includes(tab)) {
    tab = "insights";
    btn = document.getElementById("mtab-insights");
  }
  MAP_STATE.activeRightTab = tab;
  MAP_STATE._userPickedInsights = (tab === "insights" && Boolean(curAsset?.isTipper));
  document.querySelectorAll("#map-right-tabs .noc-tab-btn").forEach((b) => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  ["trips", "insights", "repo", "config", "geofences"].forEach((t) => {
    const el = document.getElementById(`map-pane-${t}`);
    if (el) el.style.display = t === tab ? "block" : "none";
  });
  if (tab === "repo") loadAiTripRepo();
}

async function loadAssetShiftTrips() {
  if (!MAP_STATE.selectedAssetId) return;
  stopPlayback();
  const selAsset = MAP_STATE.assets.find((x) => x.id === MAP_STATE.selectedAssetId);
  const isTipSel = Boolean(selAsset?.isTipper);
  const loader = document.getElementById("map-trip-loading");
  if (loader) {
    loader.textContent = isTipSel
      ? "Scanning full-day GPS for Tipper haul trips..."
      : "Loading GPS track, stop hotspots & fuel pins...";
    loader.style.display = "flex";
  }

  try {
    const body = {
      assetId: MAP_STATE.selectedAssetId,
      shift: MAP_STATE.shiftChoice,
      date: (MAP_STATE.shiftChoice === "PREVIOUS" || MAP_STATE.shiftChoice === "CURRENT") ? null : (MAP_STATE.dateChoice || null),
      loadZoneIds: [...MAP_STATE.cfg.loadZoneIds],
      dumpZoneIds: [...MAP_STATE.cfg.dumpZoneIds],
      minStopMin: MAP_STATE.cfg.minStopMin,
      slowSpeedKph: MAP_STATE.cfg.slowSpeedKph,
      minTripDistM: MAP_STATE.cfg.minTripDistM,
    };
    const res = await (window.cortexFetch || fetch)("/api/cortex/map-trips", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    MAP_STATE.tripData = data;
    MAP_STATE.activeTripNo = null;

    renderSelectedAssetHeader(data);
    renderSpeedRouteOnMap(data);
    renderStopHotspotsOnMap(data);
    renderRefuelPinsOnMap(data);
    renderMapGeofences();
    renderTripAnalyticsTab(data);
    renderInsightsTab(data);
    setupPlaybackBar(data);
    updateAiRepoCounter(data.aiDiscovery?.repoStats);
  } catch (err) {
    console.error("map-trips error:", err);
  } finally {
    if (loader) loader.style.display = "none";
  }
}

function renderSelectedAssetHeader(d) {
  const a = d.asset || {};
  const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  setTxt("mr-asset-name", a.name || "—");
  setTxt("mr-asset-meta", `${a.assetClass || ""} · ${a.site || ""} · ${d.shift?.label || ""}`);
  const icoEl = document.getElementById("mr-asset-ico");
  if (icoEl) icoEl.innerHTML = getEquipSvg(a.iconCategory || "other", "#FFFFFF", 18);
  const badge = document.getElementById("mr-tipper-badge");
  if (badge) {
    badge.className = a.isTipper ? "badge badge-indigo" : "badge badge-neutral";
    badge.textContent = a.isTipper ? "Tipper · Trips ON" : "No Trips · Track & Dwell";
  }

  // Strictly show Tipper-only tabs (AI Trips, AI Repo, Config) ONLY for Tippers!
  // For Dozers, Excavators, Drills, Cranes, Tankers, Graders -> hide trip tabs & show Stops & Fuel.
  const isTip = Boolean(a.isTipper);
  ["mtab-trips", "mtab-repo", "mtab-config"].forEach((id) => {
    const btn = document.getElementById(id);
    if (btn) btn.style.display = isTip ? "" : "none";
  });
  if (!isTip && ["trips", "repo", "config"].includes(MAP_STATE.activeRightTab)) {
    switchMapRightTab("insights", document.getElementById("mtab-insights"));
  } else if (isTip && MAP_STATE.activeRightTab === "insights" && !MAP_STATE._userPickedInsights) {
    switchMapRightTab("trips", document.getElementById("mtab-trips"));
  }
}

function renderSpeedRouteOnMap(d) {
  const ly = MAP_STATE.layers.route;
  const hl = MAP_STATE.layers.tripHighlight;
  if (!ly) return;
  ly.clearLayers();
  if (hl) hl.clearLayers();

  const segs = d.segments || [];
  const allCoords = [];
  segs.forEach((seg) => {
    const col = SPEED_COLORS[seg.band] || "#4F7FF0";
    const weight = seg.band === "slow" ? 5.2 : 3.8;
    const pl = L.polyline(seg.coords, {
      color: col,
      weight,
      opacity: seg.band === "slow" ? 0.95 : 0.86,
      lineCap: "round",
    });
    const bandLbl = seg.band === "slow" ? "Slow / Congestion" : seg.band === "moderate" ? "Moderate Haul" : seg.band === "optimal" ? "Optimal Haul" : "High Speed";
    pl.bindTooltip(`<strong>${bandLbl}</strong> · Avg ${seg.avgKph} km/h`, { sticky: true });
    pl.addTo(ly);
    seg.coords.forEach((c) => allCoords.push(c));
  });

  // Start & End markers for the shift track
  const pb = d.playback || [];
  if (pb.length >= 2) {
    const st = pb[0], en = pb[pb.length - 1];
    L.circleMarker([st[0], st[1]], { radius: 6, color: "#fff", weight: 2, fillColor: "#5B5CF6", fillOpacity: 1 })
      .bindTooltip(`Shift Start · ${st[4]} IST`).addTo(ly);
    L.circleMarker([en[0], en[1]], { radius: 6, color: "#fff", weight: 2, fillColor: "#0F172A", fillOpacity: 1 })
      .bindTooltip(`Shift End · ${en[4]} IST`).addTo(ly);
  }

  if (allCoords.length >= 2 && MAP_STATE.map) {
    MAP_STATE.map.fitBounds(L.latLngBounds(allCoords).pad(0.10), { maxZoom: 17 });
  }
}

function renderStopHotspotsOnMap(d) {
  const ly = MAP_STATE.layers.stops;
  if (!ly) return;
  ly.clearLayers();

  (d.stopClusters || []).forEach((cl, idx) => {
    const r = Math.min(22, Math.max(9, 7 + Math.sqrt(cl.totalMin) * 1.15));
    const col = cl.stopType === "Load Queue" ? "#5B5CF6" : cl.stopType === "Dump Queue" ? "#F59E0B" : "#EF4444";
    const m = L.circleMarker([cl.lat, cl.lon], {
      radius: r,
      color: "#FFFFFF",
      weight: 2,
      fillColor: col,
      fillOpacity: 0.72,
    });
    m.bindTooltip(
      `<div style="font-size:11.5px;line-height:1.35">
        <strong>Stop Hotspot #${idx + 1} · ${cl.stopType}</strong><br/>
        Zone: ${cl.zoneName}<br/>
        <strong>${cl.visitCount} stops</strong> · Total <strong>${fmtMins(cl.totalMin)}</strong> (avg ${cl.avgMin}m)
      </div>`,
      { direction: "top" }
    );
    m.addTo(ly);
  });
}

function renderRefuelPinsOnMap(d) {
  const ly = MAP_STATE.layers.refuels;
  if (!ly) return;
  ly.clearLayers();

  const pts = d.refuelPoints || [];
  pts.forEach((rf) => {
    const col = rf.isDrain ? "#EF4444" : "#10B981";
    const icon = L.divIcon({
      className: "cortex-refuel-pin",
      html: `<div class="rf-drop" style="background:${col}">⛽<span>${rf.isDrain ? "-" : "+"}${Math.round(rf.volumeL)}L</span></div>`,
      iconSize: [54, 24],
      iconAnchor: [27, 12],
    });
    L.marker([rf.lat, rf.lon], { icon, zIndexOffset: 700 })
      .bindTooltip(
        `<div style="font-size:11.5px"><strong>${rf.event}: ${rf.volumeL} L</strong><br/>${rf.timeIst}<br/><span style="opacity:.8">${rf.address || (window.CORTEX_CLIENT_LABEL || "Site")}</span></div>`,
        { direction: "top" }
      )
      .addTo(ly);
  });
}

function highlightSingleTrip(tripNo) {
  const hl = MAP_STATE.layers.tripHighlight;
  if (!hl || !MAP_STATE.tripData) return;
  hl.clearLayers();

  if (MAP_STATE.activeTripNo === tripNo) {
    MAP_STATE.activeTripNo = null;
    renderTripAnalyticsTab(MAP_STATE.tripData);
    return;
  }
  MAP_STATE.activeTripNo = tripNo;
  const t = (MAP_STATE.tripData.trips || []).find((x) => x.tripNo === tripNo);
  if (!t) return;

  const boundsPts = [];
  if (t.outboundPath?.length >= 2) {
    L.polyline(t.outboundPath, { color: "#5B5CF6", weight: 6, opacity: 0.95 })
      .bindTooltip(`Trip #${t.tripNo} Loaded Haul (${t.loadZone} → ${t.dumpZone}) · ${t.outboundKm} km · ${t.drivingToDumpMin}m`)
      .addTo(hl);
    t.outboundPath.forEach((p) => boundsPts.push(p));
    L.circleMarker(t.outboundPath[0], { radius: 7, color: "#fff", weight: 2, fillColor: "#5B5CF6", fillOpacity: 1 })
      .bindTooltip(`Trip #${t.tripNo} Load Exit (${t.startIst})`).addTo(hl);
    L.circleMarker(t.outboundPath[t.outboundPath.length - 1], { radius: 7, color: "#fff", weight: 2, fillColor: "#F59E0B", fillOpacity: 1 })
      .bindTooltip(`Trip #${t.tripNo} Dump Arrival · Wait ${t.dumpWaitMin}m`).addTo(hl);
  }
  if (t.returnPath?.length >= 2) {
    L.polyline(t.returnPath, { color: "#14B8A6", weight: 5, dashArray: "8 6", opacity: 0.95 })
      .bindTooltip(`Trip #${t.tripNo} Return Trip (Empty) · ${t.returnKm} km · ${t.returnDrivingMin}m`)
      .addTo(hl);
    t.returnPath.forEach((p) => boundsPts.push(p));
  }
  if (boundsPts.length && MAP_STATE.map) {
    MAP_STATE.map.fitBounds(L.latLngBounds(boundsPts).pad(0.24), { maxZoom: 16 });
  }
  renderTripAnalyticsTab(MAP_STATE.tripData);
}

// ----------------------------------------------------------------------------
// Right Panel Renderers: Trips | Configurator | Stop & Refuel Insights | Geofences
// ----------------------------------------------------------------------------
function renderTripAnalyticsTab(d) {
  const el = document.getElementById("map-pane-trips");
  if (!el) return;
  const s = d.summary || {};
  const a = d.asset || {};
  const ai = d.aiDiscovery || {};
  const trips = d.trips || [];

  // Guard: non-Tipper equipment (Dozer, Excavator, Drill, Crane, Grader, Tanker) do not make haul trips
  if (!a.isTipper) {
    el.innerHTML = `
      <div class="map-empty-box">
        <div style="font-weight:600;color:var(--cx-text)">Trip Analytics is Tipper-Only</div>
        <div style="font-size:12px;color:var(--cx-text-muted);margin-top:4px">${a.assetClass || "This equipment"} does not make haul trips. View its GPS track, stop hotspots, and refuel/drain pins under <strong>Stops &amp; Fuel</strong>.</div>
      </div>`;
    return;
  }

  if (!s.rawPoints) {
    el.innerHTML = `
      <div class="map-empty-box">
        <div style="font-weight:600;color:var(--cx-text)">No GPS points recorded in this window</div>
        <div style="font-size:12px;color:var(--cx-text-muted);margin-top:4px">${d.shift?.label || ""}</div>
        <div style="margin-top:10px;display:flex;gap:6px;justify-content:center;flex-wrap:wrap">
          <button class="btn btn-secondary" onclick="setMapShift('ALL_DAY', document.querySelector('[data-shift=ALL_DAY]'))">Try Full Day</button>
          <button class="btn btn-primary" onclick="pickNextActiveTipper()">Jump to Active Tipper</button>
        </div>
      </div>`;
    return;
  }

  // Driving vs Wait split percentages
  const totTime = Math.max(1, (s.drivingMin || 0) + (s.waitStopMin || 0));
  const drvPct = Math.round(((s.drivingMin || 0) / totTime) * 100);
  const waitPct = 100 - drvPct;

  const isVerifiedRepo = ai.status === "verified";
  const hasHubs = Boolean(ai.loadHub?.center?.length === 2 && ai.dumpHub?.center?.length === 2);
  const defLoadNm = (ai.loadHub?.name || `Load Face · ${a.site}`).replace(/"/g, "&quot;");
  const defDumpNm = (ai.dumpHub?.name || `Dump Yard · ${a.site}`).replace(/"/g, "&quot;");

  // 1. Hero AI Trip Discovery & Human-in-the-Loop Feedback Card (Surprises Customer Immediately!)
  let html = "";
  if (ai.status === "discovered" || ai.status === "verified") {
    html += `
      <div class="ai-disc-card ${isVerifiedRepo ? "verified" : ""}">
        <div class="ai-disc-head">
          <span class="ai-spark-pill">${isVerifiedRepo ? "✓ AI Repository Verified" : "✨ AI Trip Pattern Detected"}</span>
          <span class="ai-conf-pill mono">${ai.confidence || 0}% conf</span>
        </div>
        <div class="ai-disc-headline">${ai.headline || ""}</div>
        <div class="ai-disc-reason">${ai.reasoning || ""}</div>

        ${hasHubs ? `
          <div class="ai-fb-bar">
            <div class="ai-fb-prompt">${isVerifiedRepo ? "Learned route active across site — refine or teach feedback:" : "Does this detected haul pattern look right? Teach Cortex-F AI:"}</div>
            <div class="ai-fb-actions">
              <button class="ai-fb-btn confirm" onclick="toggleAiTeachForm()">${isVerifiedRepo ? "✎ Rename / Update" : "✓ Confirm & Teach AI"}</button>
              <button class="ai-fb-btn" onclick="submitAiPatternFeedback('swap')" title="Swap Load Face and Dump Yard">⇄ Swap L↔D</button>
              <button class="ai-fb-btn reject" onclick="submitAiPatternFeedback('reject')" title="Mark as parking/noise so AI ignores it">✕ Not a Trip</button>
            </div>
            <div class="ai-teach-form" id="ai-teach-form">
              <div style="font-size:10.5px;font-weight:600;color:var(--cx-text)">Name this corridor to build your Mine Trip Repository:</div>
              <input type="text" class="cx-input" id="ai-teach-load" value="${defLoadNm}" placeholder="Load Face name (e.g., Seam-4 Shovel)" style="font-size:11.5px;padding:6px 8px" />
              <input type="text" class="cx-input" id="ai-teach-dump" value="${defDumpNm}" placeholder="Dump Yard name (e.g., OB Dump North)" style="font-size:11.5px;padding:6px 8px" />
              <label style="display:flex;align-items:center;gap:6px;font-size:11px;color:var(--cx-text-muted);cursor:pointer">
                <input type="checkbox" id="ai-teach-gf" checked style="accent-color:var(--cx-primary)" />
                Also save Load &amp; Dump hubs as mine geofences
              </label>
              <div style="display:flex;gap:6px;margin-top:2px">
                <button class="btn btn-primary" style="flex:1;justify-content:center;font-size:11.5px;padding:6px" onclick="submitAiPatternFeedback('confirm')">Save to AI Repository</button>
                <button class="btn btn-secondary" style="font-size:11.5px;padding:6px 9px" onclick="toggleAiTeachForm(false)">Cancel</button>
              </div>
            </div>
          </div>
        ` : ""}
      </div>
    `;
  }

  // 2. Compact 6-Tile KPI Grid
  html += `
    <div class="map-kpi-grid">
      <div class="mkpi">
        <div class="mkpi-lbl">AI Detected Trips</div>
        <div class="mkpi-val tabular" style="color:var(--cx-primary)">${s.tripCount}</div>
        <div class="mkpi-sub">${s.completedReturnTrips} full returns · ${s.totalDistKm} km</div>
      </div>
      <div class="mkpi">
        <div class="mkpi-lbl">Driving Time</div>
        <div class="mkpi-val tabular" style="color:var(--cx-green)">${fmtMins(s.drivingMin)}</div>
        <div class="mkpi-sub">${drvPct}% · Avg ${s.avgMovingKph} km/h</div>
      </div>
      <div class="mkpi">
        <div class="mkpi-lbl">Wait / Stop Time</div>
        <div class="mkpi-val tabular" style="color:var(--cx-orange)">${fmtMins(s.waitStopMin)}</div>
        <div class="mkpi-sub">${waitPct}% · ${s.stopCount} stops</div>
      </div>
      <div class="mkpi">
        <div class="mkpi-lbl">Slow Road (&lt;${d.config.slowSpeedKph}kph)</div>
        <div class="mkpi-val tabular" style="color:var(--cx-red)">${s.slowDistPct}%</div>
        <div class="mkpi-sub">${s.slowDistKm} / ${s.totalDistKm} km</div>
      </div>
      <div class="mkpi">
        <div class="mkpi-lbl">Avg Cycle / Return</div>
        <div class="mkpi-val tabular">${s.avgCycleMin ? s.avgCycleMin + "m" : "—"}</div>
        <div class="mkpi-sub">${s.avgReturnMin ? `Return ${s.avgReturnMin}m` : "Load→Dump"}</div>
      </div>
      <div class="mkpi">
        <div class="mkpi-lbl">Fuel &amp; Refuels</div>
        <div class="mkpi-val tabular" style="color:var(--cx-blue)">${s.estFuelL > 0 ? s.estFuelL + " L" : "—"}</div>
        <div class="mkpi-sub">${s.litersPerTrip ? s.litersPerTrip + " L/trip · " : ""}${s.refuelCount} refuel${s.refuelCount === 1 ? "" : "s"}</div>
      </div>
    </div>

    <div class="split-bar-card">
      <div style="display:flex;justify-content:space-between;font-size:11px;font-weight:600;margin-bottom:5px">
        <span style="color:var(--cx-green)">Driving ${drvPct}% (${fmtMins(s.drivingMin)})</span>
        <span style="color:var(--cx-orange)">Waiting / Stopped ${waitPct}% (${fmtMins(s.waitStopMin)})</span>
      </div>
      <div class="split-bar-track">
        <div style="width:${drvPct}%;background:#10B981"></div>
        <div style="width:${waitPct}%;background:#F59E0B"></div>
      </div>
    </div>
  `;

  if (!trips.length) {
    html += `
      <div class="map-empty-box" style="margin-top:8px">
        <div style="font-weight:600;color:var(--cx-text)">${ai.headline || "No repeating Load → Dump trips detected"}</div>
        <div style="font-size:11.5px;color:var(--cx-text-muted);margin-top:4px">${ai.reasoning || "Try Full Day view, select an active Tipper, or draw Load & Dump geofences."}</div>
        <div style="margin-top:9px;display:flex;gap:6px;justify-content:center;flex-wrap:wrap">
          <button class="btn btn-primary" style="font-size:11.5px" onclick="pickNextActiveTipper()">Try Active Tipper</button>
          <button class="btn btn-secondary" style="font-size:11.5px" onclick="toggleDrawStudio(true)">Draw Load/Dump Zone</button>
        </div>
      </div>`;
  } else {
    html += `
      <div style="font-size:11px;color:var(--cx-text-muted);margin-bottom:6px;display:flex;justify-content:space-between;align-items:center">
        <span>Click any trip to isolate Haul + Return · Rate 👍/👎 to train AI</span>
      </div>
      <div class="table-wrap" style="border:1px solid var(--cx-border);border-radius:9px;overflow:hidden">
        <table class="cx-table" style="font-size:11.5px">
          <thead>
            <tr>
              <th>Trip &amp; AI Tag</th>
              <th>Window</th>
              <th class="num">Drive</th>
              <th class="num">Wait</th>
              <th class="num">Return</th>
              <th class="num">Dist</th>
            </tr>
          </thead>
          <tbody>
            ${trips.map((t) => {
              const upCls = t.userVerdict === "up" ? "voted-up" : "";
              const dnCls = t.userVerdict === "down" ? "voted-down" : "";
              const disCls = t.userVerdict === "down" ? "dismissed-trip" : "";
              return `
              <tr class="trip-row ${MAP_STATE.activeTripNo === t.tripNo ? "active-trip" : ""} ${disCls}" onclick="highlightSingleTrip(${t.tripNo})" style="cursor:pointer" title="Click to highlight Loaded Haul (indigo) & Return Trip (teal)">
                <td>
                  <div style="display:flex;align-items:center;gap:4px">
                    <span class="badge badge-indigo mono">#${t.tripNo}</span>
                    <span class="badge badge-${t.aiTagTone || "positive"}" style="font-size:9.5px;padding:1px 5px">${t.aiTag || "Clean"}</span>
                  </div>
                  <div class="trip-vote-wrap" onclick="event.stopPropagation()">
                    <button class="trip-vote-btn ${upCls}" onclick="submitSingleTripVote(${t.tripNo}, 'up')" title="Confirm this trip is accurate">👍</button>
                    <button class="trip-vote-btn ${dnCls}" onclick="submitSingleTripVote(${t.tripNo}, 'down')" title="Mark false positive / not a trip">👎</button>
                    <span class="mono" style="font-size:9.5px;color:var(--cx-text-faint)">${t.aiConfidence || 85}%</span>
                  </div>
                </td>
                <td class="mono" style="font-size:10.5px">
                  ${t.startIst.slice(0, 5)}–${t.endIst.slice(0, 5)}
                  <div style="font-size:9.5px;color:var(--cx-text-faint);max-width:96px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${t.loadZone} → ${t.dumpZone}</div>
                </td>
                <td class="num" style="color:var(--cx-green);font-weight:600">${t.totalDrivingMin}m</td>
                <td class="num" style="color:var(--cx-orange)">
                  ${t.totalWaitMin}m
                  <div style="font-size:9.5px;color:var(--cx-text-faint)">${t.loadWaitMin}+${t.dumpWaitMin}</div>
                </td>
                <td class="num" style="color:var(--cx-teal);font-weight:600">${t.completeReturn ? t.returnDrivingMin + "m" : "—"}</td>
                <td class="num">
                  <strong>${t.totalKm}k</strong>
                  <div style="font-size:9.5px;color:${t.slowPct > 20 ? "var(--cx-red)" : "var(--cx-text-faint)"}">${t.slowPct}% slow</div>
                </td>
              </tr>`;
            }).join("")}
          </tbody>
        </table>
      </div>`;
  }

  el.innerHTML = html;
}

// ----------------------------------------------------------------------------
// AI Trip Feedback & Self-Learning Repository Functions
// ----------------------------------------------------------------------------
function updateAiRepoCounter(stats) {
  const el = document.getElementById("ai-repo-cnt");
  if (!el || !stats) return;
  const total = (stats.confirmedPatterns || 0) + (stats.rejectedPatterns || 0);
  el.textContent = `(${total})`;
}

function toggleAiTeachForm(force = null) {
  const f = document.getElementById("ai-teach-form");
  if (!f) return;
  const show = force !== null ? force : f.style.display !== "flex";
  f.style.display = show ? "flex" : "none";
}

async function submitAiPatternFeedback(action) {
  const d = MAP_STATE.tripData;
  const ai = d?.aiDiscovery;
  if (!d || !ai?.loadHub?.center || !ai?.dumpHub?.center) return;

  const loadName = (document.getElementById("ai-teach-load")?.value || ai.loadHub.name || "Load Face").trim();
  const dumpName = (document.getElementById("ai-teach-dump")?.value || ai.dumpHub.name || "Dump Yard").trim();
  const alsoSaveGeofences = Boolean(document.getElementById("ai-teach-gf")?.checked);

  try {
    const res = await (window.cortexFetch || fetch)("/api/cortex/ai-trips/feedback/pattern", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action,
        siteId: d.asset?.siteId,
        siteName: d.asset?.site,
        assetName: d.asset?.name,
        loadName,
        dumpName,
        loadCenter: ai.loadHub.center,
        loadRadiusM: ai.loadHub.radiusM || 150,
        dumpCenter: ai.dumpHub.center,
        dumpRadiusM: ai.dumpHub.radiusM || 150,
        sampleTrips: d.summary?.tripCount || 0,
        sampleCycleMin: d.summary?.avgCycleMin || 0,
        alsoSaveGeofences: action === "confirm" && alsoSaveGeofences,
      }),
    });
    if (!res.ok) throw new Error(await res.text());
    const out = await res.json();
    updateAiRepoCounter(out.stats);
    if (action === "confirm" && alsoSaveGeofences) {
      await refreshMapFleet(false);
    }
    if (typeof window.showCortexToast === "function") {
      window.showCortexToast(action === "confirm" ? "AI corridor saved to Trip Repository" : "Pattern rejected — AI updated", "success");
    }
    await loadAssetShiftTrips();
  } catch (err) {
    if (typeof window.showCortexToast === "function") {
      window.showCortexToast("Failed to save AI feedback: " + err.message, "error");
    }
  }
}

async function submitSingleTripVote(tripNo, verdict) {
  const d = MAP_STATE.tripData;
  if (!d) return;
  const t = (d.trips || []).find((x) => x.tripNo === tripNo);
  if (!t) return;
  t.userVerdict = verdict;
  renderTripAnalyticsTab(d);

  try {
    const res = await (window.cortexFetch || fetch)("/api/cortex/ai-trips/feedback/trip", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        assetId: d.asset?.id,
        assetName: d.asset?.name,
        date: d.shift?.date,
        shift: d.shift?.id,
        tripNo,
        verdict,
        patternId: d.aiDiscovery?.patternId,
        loadZone: t.loadZone,
        dumpZone: t.dumpZone,
        totalKm: t.totalKm,
        cycleMin: t.cycleMin,
      }),
    });
    if (res.ok) {
      const out = await res.json();
      updateAiRepoCounter(out.stats);
    }
  } catch (_) {}
}

async function loadAiTripRepo() {
  const el = document.getElementById("map-pane-repo");
  if (!el) return;
  el.innerHTML = `<div style="padding:18px;text-align:center;color:var(--cx-text-muted);font-size:12px">Loading AI Trip Pattern Repository...</div>`;
  try {
    const res = await (window.cortexFetch || fetch)("/api/cortex/ai-trips/repo");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    MAP_STATE.repoData = data;
    updateAiRepoCounter(data.stats);
    renderAiRepoTab(data);
  } catch (err) {
    el.innerHTML = `<div class="map-empty-box">Error loading repository: ${err.message}</div>`;
  }
}

async function deleteAiRepoPattern(pid) {
  const res = await (window.cortexFetch || fetch)(`/api/cortex/ai-trips/repo/${encodeURIComponent(pid)}`, { method: "DELETE" });
  if (res.ok) {
    await loadAiTripRepo();
    if (MAP_STATE.selectedAssetId) await loadAssetShiftTrips();
  }
}

function renderAiRepoTab(data) {
  const el = document.getElementById("map-pane-repo");
  if (!el) return;
  const st = data.stats || {};
  const pats = data.patterns || [];
  const fbs = data.tripFeedback || [];

  el.innerHTML = `
    <div class="map-kpi-grid" style="margin-bottom:12px">
      <div class="mkpi">
        <div class="mkpi-lbl">Learned Corridors</div>
        <div class="mkpi-val tabular" style="color:var(--cx-primary)">${st.confirmedPatterns || 0}</div>
        <div class="mkpi-sub">${st.rejectedPatterns || 0} noise patterns ignored</div>
      </div>
      <div class="mkpi">
        <div class="mkpi-lbl">AI Accuracy</div>
        <div class="mkpi-val tabular" style="color:var(--cx-green)">${st.accuracyPct != null ? st.accuracyPct + "%" : "—"}</div>
        <div class="mkpi-sub">👍 ${st.thumbsUpTrips || 0} · 👎 ${st.thumbsDownTrips || 0} trip votes</div>
      </div>
    </div>

    <div style="font-size:12px;font-weight:700;color:var(--cx-text-strong);margin-bottom:6px">Learned Mine Haul Corridors (${pats.length})</div>
    ${pats.length ? pats.map((p) => {
      const isConf = p.status === "confirmed";
      return `
        <div class="insight-row" onclick="flyToCoord(${p.loadCenter[0]}, ${p.loadCenter[1]}, 15)">
          <div class="insight-rank" style="background:${isConf ? "#EAF8EF;color:#43A566" : "#FDEDEC;color:#D85850"}">${isConf ? "✓" : "✕"}</div>
          <div style="flex:1;min-width:0">
            <div style="font-size:12px;font-weight:600;color:var(--cx-text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${p.loadName} → ${p.dumpName}</div>
            <div style="font-size:10.5px;color:var(--cx-text-muted)">${p.siteName} · ${p.corridorMeters || 0}m · ${isConf ? `Confirmed ${p.confirmedCount || 1}×` : "Ignored Noise"} · ${p.updatedAtIst || ""}</div>
          </div>
          <button class="tree-zoom-btn" style="color:var(--cx-red)" onclick="event.stopPropagation();deleteAiRepoPattern('${p.id}')" title="Remove from AI Repo">✕</button>
        </div>`;
    }).join("") : `
      <div class="map-empty-box" style="margin-bottom:12px">
        <div style="font-weight:600;color:var(--cx-text)">Repository ready to learn</div>
        <div style="font-size:11.5px;color:var(--cx-text-muted);margin-top:4px">Click any active Tipper on the map and click <strong>✓ Confirm &amp; Teach AI</strong> on its auto-detected haul pattern. Once saved, every Tipper at that site inherits it automatically!</div>
      </div>`}

    ${fbs.length ? `
      <div style="font-size:12px;font-weight:700;color:var(--cx-text-strong);margin:12px 0 6px">Recent Per-Trip Training Feedback (${fbs.length})</div>
      ${fbs.slice(0, 12).map((f) => `
        <div class="insight-row" style="cursor:default">
          <div class="insight-rank" style="background:${f.verdict === "up" ? "#EAF8EF;color:#43A566" : "#FDEDEC;color:#D85850"}">${f.verdict === "up" ? "👍" : "👎"}</div>
          <div style="flex:1;min-width:0">
            <div style="font-size:11.5px;font-weight:600;color:var(--cx-text)">${f.assetName} · Trip #${f.tripNo}</div>
            <div style="font-size:10.5px;color:var(--cx-text-muted)">${f.loadZone} → ${f.dumpZone} · ${f.totalKm} km · ${f.cycleMin}m</div>
          </div>
          <span class="mono" style="font-size:10px;color:var(--cx-text-faint)">${(f.updatedAtIst || "").slice(0, 12)}</span>
        </div>
      `).join("")}
    ` : ""}
  `;
}

function renderConfigZoneChips() {
  const lEl = document.getElementById("cfg-load-chips");
  const dEl = document.getElementById("cfg-dump-chips");
  if (!lEl || !dEl) return;

  const loads = MAP_STATE.geofences.filter((g) => g.zoneRole === "LOAD_ZONE" || g.zoneRole === "PIT_BOUNDARY");
  const dumps = MAP_STATE.geofences.filter((g) => g.zoneRole === "DUMP_ZONE" || g.zoneRole === "WEIGHBRIDGE");

  lEl.innerHTML = loads.map((g) => {
    const active = MAP_STATE.cfg.loadZoneIds.has(g.id);
    return `<button class="filter-chip ${active ? "active" : ""}" onclick="toggleCfgZone('load','${g.id}')">${g.name}</button>`;
  }).join("") || `<span style="font-size:11.5px;color:var(--cx-text-muted)">No Load Zones yet — draw one on the map.</span>`;

  dEl.innerHTML = dumps.map((g) => {
    const active = MAP_STATE.cfg.dumpZoneIds.has(g.id);
    return `<button class="filter-chip ${active ? "active" : ""}" onclick="toggleCfgZone('dump','${g.id}')">${g.name}</button>`;
  }).join("") || `<span style="font-size:11.5px;color:var(--cx-text-muted)">No Dump Zones yet — draw one on the map.</span>`;
}

function toggleCfgZone(kind, gid) {
  const set = kind === "load" ? MAP_STATE.cfg.loadZoneIds : MAP_STATE.cfg.dumpZoneIds;
  if (set.has(gid)) set.delete(gid);
  else set.add(gid);
  renderConfigZoneChips();
}

function applyTripConfigurator() {
  MAP_STATE.cfg.minStopMin = Number(document.getElementById("cfg-min-stop")?.value || 2);
  MAP_STATE.cfg.slowSpeedKph = Number(document.getElementById("cfg-slow-kph")?.value || 8);
  MAP_STATE.cfg.minTripDistM = Number(document.getElementById("cfg-min-dist")?.value || 250);
  const legEl = document.getElementById("legend-slow-kph");
  if (legEl) legEl.textContent = `< ${MAP_STATE.cfg.slowSpeedKph} km/h`;
  switchMapRightTab("trips", document.getElementById("mtab-trips"));
  loadAssetShiftTrips();
}

function resetTripConfigurator() {
  MAP_STATE.cfg.loadZoneIds.clear();
  MAP_STATE.cfg.dumpZoneIds.clear();
  MAP_STATE.cfg.minStopMin = 2.0;
  MAP_STATE.cfg.slowSpeedKph = 8.0;
  MAP_STATE.cfg.minTripDistM = 250;
  ["cfg-min-stop", "cfg-slow-kph", "cfg-min-dist"].forEach((id, i) => {
    const el = document.getElementById(id);
    if (el) el.value = [2, 8, 250][i];
  });
  ["cfg-min-stop-val", "cfg-slow-kph-val", "cfg-min-dist-val"].forEach((id, i) => {
    const el = document.getElementById(id);
    if (el) el.textContent = ["2 min", "8 km/h", "250 m"][i];
  });
  renderConfigZoneChips();
  loadAssetShiftTrips();
}

function renderInsightsTab(d) {
  const el = document.getElementById("map-pane-insights");
  if (!el) return;
  const s = d.summary || {};
  const mix = s.speedMixKm || { slow: 0, moderate: 0, optimal: 0, fast: 0 };
  const tot = Math.max(0.01, mix.slow + mix.moderate + mix.optimal + mix.fast);
  const pct = (v) => Math.round((v / tot) * 100);

  const clusters = d.stopClusters || [];
  const refuels = d.refuelPoints || [];

  el.innerHTML = `
    <div style="margin-bottom:14px">
      <div style="font-size:12px;font-weight:600;color:var(--cx-text);margin-bottom:6px">Haul Road Speed Profile (${s.totalDistKm} km)</div>
      <div class="split-bar-track" style="height:10px">
        <div style="width:${pct(mix.slow)}%;background:#EF4444" title="Slow: ${mix.slow} km"></div>
        <div style="width:${pct(mix.moderate)}%;background:#F59E0B" title="Moderate: ${mix.moderate} km"></div>
        <div style="width:${pct(mix.optimal)}%;background:#10B981" title="Optimal: ${mix.optimal} km"></div>
        <div style="width:${pct(mix.fast)}%;background:#8B5CF6" title="Fast: ${mix.fast} km"></div>
      </div>
      <div class="speed-mix-grid">
        <div><span class="swatch-dot" style="background:#EF4444"></span>Slow (&lt;${d.config.slowSpeedKph}): <strong>${mix.slow} km</strong> (${pct(mix.slow)}%)</div>
        <div><span class="swatch-dot" style="background:#F59E0B"></span>Moderate: <strong>${mix.moderate} km</strong> (${pct(mix.moderate)}%)</div>
        <div><span class="swatch-dot" style="background:#10B981"></span>Optimal: <strong>${mix.optimal} km</strong> (${pct(mix.optimal)}%)</div>
        <div><span class="swatch-dot" style="background:#8B5CF6"></span>Fast (&gt;35): <strong>${mix.fast} km</strong> (${pct(mix.fast)}%)</div>
      </div>
    </div>

    <div style="margin-bottom:14px">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
        <span style="font-size:12px;font-weight:600;color:var(--cx-text)">Typical Stop Points &amp; Bottlenecks (${clusters.length})</span>
        <span style="font-size:10.5px;color:var(--cx-text-muted)">Click to fly on map</span>
      </div>
      ${clusters.length ? clusters.slice(0, 8).map((cl, i) => `
        <div class="insight-row" onclick="flyToCoord(${cl.lat}, ${cl.lon}, 16)">
          <div class="insight-rank" style="background:${cl.stopType === "Load Queue" ? "#EEF0FF;color:#5B5CF6" : cl.stopType === "Dump Queue" ? "#FFF3E8;color:#E77A2D" : "#FDEDEC;color:#D85850"}">#${i + 1}</div>
          <div style="flex:1;min-width:0">
            <div style="font-size:12px;font-weight:600;color:var(--cx-text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${cl.zoneName}</div>
            <div style="font-size:10.5px;color:var(--cx-text-muted)">${cl.stopType} · ${cl.visitCount} visit${cl.visitCount === 1 ? "" : "s"} · avg ${cl.avgMin}m</div>
          </div>
          <div class="mono" style="font-size:12px;font-weight:700;color:var(--cx-orange)">${fmtMins(cl.totalMin)}</div>
        </div>
      `).join("") : `<div style="font-size:12px;color:var(--cx-text-muted);padding:10px">No stops ≥ ${d.config.minStopMin} min in this shift.</div>`}
    </div>

    <div>
      <div style="font-size:12px;font-weight:600;color:var(--cx-text);margin-bottom:6px">Refuel &amp; Fuel Drop Points (${refuels.length} in shift)</div>
      ${refuels.length ? refuels.map((rf) => {
        const safeVeh = String(d.asset?.name || "").replace(/'/g, "\\'");
        const safeSt = String(rf.startTime || (d.date ? `${d.date} ${rf.timeIst || "00:00:00"}` : "")).replace(/'/g, "\\'");
        const safeAd = String(rf.address || "").replace(/'/g, "\\'");
        const dfBtn = rf.isDrain
          ? `<button class="df-inline-btn" style="margin-left:4px" onclick="event.stopPropagation();if(typeof openDrainForensics==='function') openDrainForensics({ assetId: ${Number(d.asset?.id || 0)}, vehicle: '${safeVeh}', startTime: '${safeSt}', endTime: '${safeSt}', volume: ${Number(rf.volumeL || 0)}, address: '${safeAd}' })" title="Open Drain Forensics Case File">Forensics ↗</button>`
          : "";
        return `
        <div class="insight-row" onclick="flyToCoord(${rf.lat}, ${rf.lon}, 16)">
          <div class="insight-rank" style="background:${rf.isDrain ? "#FDEDEC;color:#D85850" : "#EAF8EF;color:#43A566"}">⛽</div>
          <div style="flex:1;min-width:0">
            <div style="font-size:12px;font-weight:600;color:var(--cx-text)">${rf.event} · ${rf.timeIst}</div>
            <div style="font-size:10.5px;color:var(--cx-text-muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${rf.address || (window.CORTEX_CLIENT_LABEL || "Site Area")}</div>
          </div>
          <div class="mono" style="font-size:12px;font-weight:700;color:${rf.isDrain ? "var(--cx-red)" : "var(--cx-green)"}">${rf.isDrain ? "-" : "+"}${rf.volumeL} L</div>
          ${dfBtn}
        </div>`;
      }).join("") : `<div style="font-size:11.5px;color:var(--cx-text-muted);padding:8px 0">No refuel events for this asset in this shift. Recent fleet refuels (${MAP_STATE.refuelOverview.length} in 48h):</div>` +
        MAP_STATE.refuelOverview.slice(0, 5).map((rf) => {
          const safeVeh = String(rf.vehicle || "").replace(/'/g, "\\'");
          const safeSt = String(rf.startTime || "").replace(/'/g, "\\'");
          const safeAd = String(rf.address || "").replace(/'/g, "\\'");
          const dfBtn = rf.isDrain
            ? `<button class="df-inline-btn" style="margin-left:4px" onclick="event.stopPropagation();if(typeof openDrainForensics==='function') openDrainForensics({ assetId: ${Number(rf.assetId || 0)}, vehicle: '${safeVeh}', startTime: '${safeSt}', endTime: '${safeSt}', volume: ${Number(rf.volumeL || 0)}, address: '${safeAd}' })" title="Open Drain Forensics Case File">Forensics ↗</button>`
            : "";
          return `
          <div class="insight-row" onclick="selectMapAsset(${rf.assetId}, true)">
            <div class="insight-rank" style="background:${rf.isDrain ? "#FDEDEC;color:#D85850" : "#EAF8EF;color:#43A566"}">⛽</div>
            <div style="flex:1;min-width:0">
              <div style="font-size:11.5px;font-weight:600;color:var(--cx-text)">${rf.vehicle}</div>
              <div style="font-size:10.5px;color:var(--cx-text-muted)">${rf.startTime.slice(5, 16)} · ${rf.site}</div>
            </div>
            <div class="mono" style="font-size:11.5px;font-weight:700;color:${rf.isDrain ? "var(--cx-red)" : "var(--cx-green)"}">${rf.isDrain ? "-" : "+"}${rf.volumeL} L</div>
            ${dfBtn}
          </div>`;
        }).join("")}
    </div>
  `;
}

function renderGeofenceManager() {
  const el = document.getElementById("map-pane-geofences");
  if (!el) return;
  const gfs = MAP_STATE.geofences || [];

  el.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
      <span style="font-size:12px;font-weight:600;color:var(--cx-text)">Active Mine Geofences (${gfs.length})</span>
      <button class="btn btn-primary" style="font-size:11.5px;padding:5px 10px" onclick="toggleDrawStudio(true)">+ Draw Geofence</button>
    </div>
    <div style="display:flex;flex-direction:column;gap:6px">
      ${gfs.map((g) => {
        const meta = ZONE_ROLE_META[g.zoneRole] || { label: g.type, color: "#5B5CF6", badge: "badge-neutral" };
        const sizeTxt = g.shape === "circle" ? `Circle · r=${Math.round(g.radiusM)}m` : `Polygon · ${g.areaHa} ha`;
        return `
          <div class="insight-row" onclick="zoomToGeofence('${g.id}')">
            <span class="swatch-dot" style="background:${g.color || meta.color};width:10px;height:10px;flex-shrink:0"></span>
            <div style="flex:1;min-width:0">
              <div style="font-size:12px;font-weight:600;color:var(--cx-text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${g.name}</div>
              <div style="font-size:10.5px;color:var(--cx-text-muted)">${meta.label} · ${sizeTxt} · ${g.source === "custom" ? "Custom" : "Beta Zone"}</div>
            </div>
            ${g.source === "custom" ? `<button class="tree-zoom-btn" style="color:var(--cx-red)" onclick="event.stopPropagation();deleteCustomGeofence('${g.id}')" title="Delete custom geofence">✕</button>` : `<span class="badge badge-neutral" style="font-size:9.5px">BETA</span>`}
          </div>`;
      }).join("")}
    </div>
  `;
}

function flyToCoord(lat, lon, zoom = 16) {
  if (MAP_STATE.map) MAP_STATE.map.setView([lat, lon], zoom, { animate: true });
}

function pickNextActiveTipper() {
  const tippers = MAP_STATE.assets.filter((a) => a.isTipper && a.hasGps && a.reportedToday);
  const pick = tippers.find((t) => t.id === 19074) || tippers.find((t) => t.id === 19080) || tippers[0];
  if (pick) selectMapAsset(pick.id, true);
}

// ----------------------------------------------------------------------------
// Route Playback Bar (Animated Rotating Equipment Icon along Shift Route)
// ----------------------------------------------------------------------------
function setupPlaybackBar(d) {
  stopPlayback();
  const bar = document.getElementById("map-playback-bar");
  const pts = d.playback || [];
  if (!bar) return;
  if (pts.length < 2) {
    bar.style.display = "none";
    return;
  }
  bar.style.display = "flex";
  MAP_STATE.pb.idx = 0;
  const slider = document.getElementById("pb-slider");
  if (slider) { slider.max = pts.length - 1; slider.value = 0; }
  updatePlaybackFrame(0);
}

function updatePlaybackFrame(idx) {
  const pts = MAP_STATE.tripData?.playback || [];
  if (!pts.length || !MAP_STATE.layers.playback) return;
  const p = pts[Math.max(0, Math.min(pts.length - 1, idx))];
  MAP_STATE.pb.idx = idx;

  const slider = document.getElementById("pb-slider");
  if (slider) slider.value = idx;
  const timeEl = document.getElementById("pb-time");
  const spdEl = document.getElementById("pb-spd");
  if (timeEl) timeEl.textContent = `${p[4]} IST`;
  const spd = p[2] || 0;
  const col = spd < MAP_STATE.cfg.slowSpeedKph ? "#EF4444" : spd < 18 ? "#F59E0B" : spd < 35 ? "#10B981" : "#8B5CF6";
  if (spdEl) { spdEl.textContent = `${spd.toFixed(1)} km/h`; spdEl.style.color = col; }

  const cat = MAP_STATE.tripData?.asset?.iconCategory || "tipper";
  const icon = L.divIcon({
    className: "cortex-pb-marker",
    html: `<div class="pb-veh" style="background:${col};transform:rotate(${Math.round(p[3] || 0)}deg)">${getEquipSvg(cat, "#FFFFFF", 16)}</div>`,
    iconSize: [30, 30],
    iconAnchor: [15, 15],
  });

  if (!MAP_STATE.pb.marker) {
    MAP_STATE.pb.marker = L.marker([p[0], p[1]], { icon, zIndexOffset: 1000 }).addTo(MAP_STATE.layers.playback);
  } else {
    MAP_STATE.pb.marker.setLatLng([p[0], p[1]]);
    MAP_STATE.pb.marker.setIcon(icon);
  }
}

function togglePlayback() {
  if (MAP_STATE.pb.playing) {
    stopPlayback();
    return;
  }
  const pts = MAP_STATE.tripData?.playback || [];
  if (pts.length < 2) return;
  if (MAP_STATE.pb.idx >= pts.length - 1) MAP_STATE.pb.idx = 0;
  MAP_STATE.pb.playing = true;
  const btn = document.getElementById("pb-play-btn");
  if (btn) btn.textContent = "❚❚";

  const stepMs = Math.max(45, Math.round(320 / MAP_STATE.pb.speed));
  MAP_STATE.pb.timer = setInterval(() => {
    if (MAP_STATE.pb.idx >= pts.length - 1) {
      stopPlayback();
      return;
    }
    updatePlaybackFrame(MAP_STATE.pb.idx + 1);
  }, stepMs);
}

function stopPlayback() {
  MAP_STATE.pb.playing = false;
  if (MAP_STATE.pb.timer) { clearInterval(MAP_STATE.pb.timer); MAP_STATE.pb.timer = null; }
  const btn = document.getElementById("pb-play-btn");
  if (btn) btn.textContent = "▶";
  if (MAP_STATE.layers.playback) {
    MAP_STATE.layers.playback.clearLayers();
    MAP_STATE.pb.marker = null;
  }
}

function cyclePlaybackSpeed() {
  const speeds = [1, 3, 6, 12];
  const next = speeds[(speeds.indexOf(MAP_STATE.pb.speed) + 1) % speeds.length];
  MAP_STATE.pb.speed = next;
  const btn = document.getElementById("pb-speed-btn");
  if (btn) btn.textContent = `${next}×`;
  if (MAP_STATE.pb.playing) {
    const cur = MAP_STATE.pb.idx;
    stopPlayback();
    MAP_STATE.pb.idx = cur;
    togglePlayback();
  }
}
