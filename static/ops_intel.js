// =========================================================================
// 🛰️ KPG • PLANNER — OPERATIONS INTELLIGENCE SUITE (VER 3.0 READ-ONLY 100%)
//    1. Interactive Thailand GPS Map & Permit Command Center
//    2. NTP Contract & Expiry Radar
//    3. Equipment Readiness 10-Category Matrix, Carport & PV Panel Stock
// =========================================================================

let opsPermitData = null;
let opsNtpData = null;
let opsEquipData = null;

let opsLeafletMap = null;
let opsTileLayer = null;
let opsMarkerLayer = null;
let opsNtpChart = null;
let opsActivePermitPipelineKey = null;
let opsCurrentEquipSubView = 'matrix';

function _opsEsc(s) {
  return String(s === null || s === undefined ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function _opsJumpToProject(projectId) {
  if (!projectId) return;
  if (typeof switchTab === 'function') switchTab('project');
  if (typeof selectProject === 'function') {
    setTimeout(() => selectProject(projectId), 80);
  }
}

function _opsCopyText(text, label) {
  if (!text) return;
  navigator.clipboard.writeText(text).then(() => {
    if (typeof showToast === 'function') showToast(`คัดลอก ${label || 'ข้อมูล'} เรียบร้อยแล้ว`, 'success');
  }).catch(() => {});
}

function _opsToggleAmrPass(elId, rawPass) {
  const el = document.getElementById(elId);
  if (!el) return;
  const shown = el.getAttribute('data-shown') === '1';
  if (shown) {
    el.innerText = '••••••••';
    el.setAttribute('data-shown', '0');
  } else {
    el.innerText = rawPass;
    el.setAttribute('data-shown', '1');
  }
}

async function refreshOpsIntelAll() {
  if (typeof showToast === 'function') showToast('กำลังซิงก์ข้อมูล 6 แท็บล่าสุดจาก Google Sheet (Read-Only)...', 'success');
  try {
    const res = await fetch('/api/ops/refresh', { method: 'POST' });
    if (!res.ok) throw new Error('ซิงก์ไม่สำเร็จ');
    opsPermitData = null;
    opsNtpData = null;
    opsEquipData = null;
    if (currentTab === 'map-permit') await loadPermitMapTab(true);
    else if (currentTab === 'ntp') await loadNtpRadarTab(true);
    else if (currentTab === 'equipment') await loadEquipmentTab(true);
    if (typeof showToast === 'function') showToast('ซิงก์ข้อมูล Operations Intel ล่าสุดเรียบร้อยแล้ว ✅', 'success');
  } catch (err) {
    if (typeof showToast === 'function') showToast('เกิดข้อผิดพลาดในการซิงก์: ' + err.message, 'error');
  }
}

function _opsUpdateNtpSidebarBadge(count) {
  const badge = document.getElementById('nav-ntp-badge');
  if (!badge) return;
  if (count > 0) {
    badge.innerText = count;
    badge.classList.remove('hidden');
  } else {
    badge.classList.add('hidden');
  }
}

// Fetch NTP urgent badge gently on initial load (non-blocking)
document.addEventListener('DOMContentLoaded', () => {
  setTimeout(async () => {
    try {
      const r = await fetch('/api/ops/ntp-radar?include_cc=false');
      if (r.ok) {
        const d = await r.json();
        opsNtpData = d;
        _opsUpdateNtpSidebarBadge(d.summary ? d.summary.expired_active : 0);
      }
    } catch (e) {}
  }, 1200);
});

// =========================================================================
// 1. INTERACTIVE THAILAND GPS MAP & PERMIT COMMAND CENTER
// =========================================================================
async function loadPermitMapTab(forceReload = false) {
  const includeCc = document.getElementById('ops-permit-include-cc')?.checked || false;
  if (!opsPermitData || forceReload || opsPermitData.include_cc !== includeCc) {
    try {
      const res = await fetch(`/api/ops/permit-map?include_cc=${includeCc}&t=${Date.now()}`);
      if (!res.ok) throw new Error('HTTP ' + res.status);
      opsPermitData = await res.json();
    } catch (err) {
      if (typeof showToast === 'function') showToast('โหลดข้อมูลแผนที่และใบอนุญาตไม่สำเร็จ: ' + err.message, 'error');
      return;
    }
  }

  const d = opsPermitData;
  const s = d.summary || {};
  const setTxt = (id, v) => { const e = document.getElementById(id); if (e) e.innerText = v; };

  setTxt('ops-permit-synced-at', d.synced_at || '-');
  setTxt('ops-pm-kpi-total', s.total_sites ?? 0);
  setTxt('ops-pm-kpi-energized', `จ่ายไฟแล้ว ${s.energized_sites ?? 0} ไซต์`);
  setTxt('ops-pm-kpi-gps', `${s.gps_mapped_sites ?? 0} / ${s.total_sites ?? 0}`);
  setTxt('ops-pm-kpi-o1', `${s.o1_approved ?? 0} / ${(s.o1_approved ?? 0) + (s.o1_submitted ?? 0)}`);
  setTxt('ops-pm-kpi-o1-sub', `กำลังยื่น/ดำเนินการ ${s.o1_submitted ?? 0} ไซต์`);
  setTxt('ops-pm-kpi-parallel', s.parallel_active ?? 0);
  setTxt('ops-pm-kpi-pr', s.avg_pr_ratio ? `${s.avg_pr_ratio}%` : '-');
  setTxt('ops-pm-kpi-yield', `Yield รวม ${Number(s.total_yield_mwh || 0).toLocaleString()} MWh/ปี`);

  // Populate filter dropdowns preserving current selection
  _opsPopulateSelect('ops-permit-lot-filter', d.filters?.lots || [], 'ทุก Lot');
  _opsPopulateSelect('ops-permit-region-filter', d.filters?.regions || [], 'ทุกภาค');

  renderPermitPipeline(d.pipeline || []);
  renderPermitTable();
  setTimeout(() => renderThailandGpsMap(), 80);
}

function _opsPopulateSelect(id, items, defaultLabel) {
  const sel = document.getElementById(id);
  if (!sel) return;
  const prev = sel.value || 'ALL';
  sel.innerHTML = `<option value="ALL">${defaultLabel}</option>` +
    items.map(v => `<option value="${_opsEsc(v)}">${_opsEsc(v)}</option>`).join('');
  if (items.includes(prev)) sel.value = prev;
}

function _getPermitFilteredRows() {
  if (!opsPermitData) return [];
  const q = (document.getElementById('ops-permit-search')?.value || '').trim().toLowerCase();
  const lotF = document.getElementById('ops-permit-lot-filter')?.value || 'ALL';
  const regF = document.getElementById('ops-permit-region-filter')?.value || 'ALL';
  const stF = document.getElementById('ops-permit-stage-filter')?.value || 'ALL';

  return (opsPermitData.rows || []).filter(r => {
    if (lotF !== 'ALL' && r.lot !== lotF) return false;
    if (regF !== 'ALL' && r.region !== regF) return false;
    if (opsActivePermitPipelineKey && r.permits?.[opsActivePermitPipelineKey]?.status === 'APPROVED') return false;
    if (stF === 'MISSING_O1' && r.permits?.o1?.status === 'APPROVED') return false;
    if (stF === 'MISSING_DRAWING' && r.permits?.drawing?.status === 'APPROVED') return false;
    if (stF === 'MISSING_PARALLEL' && r.permits?.parallel?.status === 'APPROVED') return false;
    if (stF === 'HAS_ISSUE') {
      const anyIss = Object.values(r.permits || {}).some(p => p.status === 'ISSUE');
      if (!anyIss) return false;
    }
    if (stF === 'HAS_AMR' && !r.amr_user && !r.amr_pass) return false;
    if (q) {
      const hay = `${r.name} ${r.lot} ${r.province} ${r.region} ${r.contractor} ${r.contact_name} ${r.contact_phone} ${r.investor} ${r.amr_user}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function renderThailandGpsMap() {
  const mapEl = document.getElementById('ops-thailand-map');
  if (!mapEl || typeof L === 'undefined') return;

  if (!opsLeafletMap) {
    mapEl.classList.add('cy-map-road');
    opsLeafletMap = L.map(mapEl, { zoomControl: true }).setView([13.9, 101.0], 6);

    const osmRoadLayer = L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19,
      attribution: '&copy; OpenStreetMap contributors'
    });
    const esriSatLayer = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', {
      maxZoom: 19,
      attribution: '&copy; Esri World Imagery'
    });

    opsTileLayer = osmRoadLayer;
    osmRoadLayer.addTo(opsLeafletMap);

    L.control.layers(
      {
        '🗺️ แผนที่ถนน (ไทย)': osmRoadLayer,
        '🛰️ ภาพถ่ายดาวเทียม': esriSatLayer
      },
      null,
      { position: 'topright', collapsed: false }
    ).addTo(opsLeafletMap);

    opsLeafletMap.on('baselayerchange', function(e) {
      if (e.name && e.name.includes('ดาวเทียม')) {
        mapEl.classList.remove('cy-map-road');
      } else {
        mapEl.classList.add('cy-map-road');
      }
    });

    opsMarkerLayer = L.layerGroup().addTo(opsLeafletMap);
  } else {
    opsLeafletMap.invalidateSize();
  }

  opsMarkerLayer.clearLayers();
  const rows = _getPermitFilteredRows();
  const bounds = [];

  rows.forEach(r => {
    if (r.lat === null || r.lng === null || r.lat === undefined || r.lng === undefined) return;
    let color = '#38bdf8'; // On Track (Sky)
    let stLabel = 'ตามแผนงาน';
    if (r.is_energized) { color = '#22c55e'; stLabel = 'จ่ายไฟแล้ว (Energized)'; }
    else if (r.project_status === 'DELAYED') { color = '#f43f5e'; stLabel = 'ล่าช้ากว่าแผน'; }
    else if (r.project_status === 'SLIGHT_DELAY') { color = '#f59e0b'; stLabel = 'ล่าช้าเล็กน้อย'; }

    const marker = L.circleMarker([r.lat, r.lng], {
      radius: 7,
      fillColor: color,
      color: '#ffffff',
      weight: 1.5,
      opacity: 0.95,
      fillOpacity: 0.9
    });

    const gmapsUrl = `https://www.google.com/maps?q=${r.lat},${r.lng}`;
    const phoneLink = r.contact_phone && r.contact_phone !== '-'
      ? `<a href="tel:${_opsEsc(r.contact_phone.replace(/[^0-9+]/g, ''))}" style="color:#38bdf8;text-decoration:underline;">${_opsEsc(r.contact_phone)}</a>`
      : '-';
    const amrBlock = (r.amr_user || r.amr_pass)
      ? `<div style="margin-top:4px;font-size:11px;padding:4px 6px;border-radius:6px;background:rgba(148,163,184,0.12);">🔑 AMR: <b>${_opsEsc(r.amr_user || '-')}</b> / <code>${_opsEsc(r.amr_pass || '-')}</code></div>`
      : '';
    const jumpBtn = r.project_id
      ? `<button onclick="_opsJumpToProject('${_opsEsc(r.project_id)}')" style="background:#e8491d;color:#fff;border:none;border-radius:6px;padding:4px 8px;font-size:11px;font-weight:600;cursor:pointer;">ดู S-Curve →</button>`
      : '';

    const popupHtml = `
      <div style="min-width:230px;font-family:Prompt,sans-serif;line-height:1.45;">
        <div style="font-weight:700;font-size:13px;margin-bottom:2px;">${_opsEsc(r.name)}</div>
        <div style="font-size:11px;opacity:0.8;margin-bottom:6px;">${_opsEsc(r.lot)} • ${r.dc_kwp} kWp • ${_opsEsc(r.province)}</div>
        <div style="font-size:11px;">📊 ผลงานจริง: <b>${r.actual_progress_pct}%</b> (แผน ${r.planned_progress_pct}%) • <span style="color:${color};font-weight:700;">${stLabel}</span></div>
        <div style="font-size:11px;">🏗️ ผู้รับเหมา: <b>${_opsEsc(r.contractor)}</b></div>
        <div style="font-size:11px;">📋 อ.1: ${_opsEsc(r.permits?.o1?.text || '-')}</div>
        <div style="font-size:11px;">📞 ${_opsEsc(r.contact_name)} (${phoneLink})</div>
        ${amrBlock}
        <div style="display:flex;gap:6px;margin-top:8px;align-items:center;">
          <a href="${gmapsUrl}" target="_blank" style="background:#0284c7;color:#fff;text-decoration:none;border-radius:6px;padding:4px 8px;font-size:11px;font-weight:600;">📍 Google Maps</a>
          ${jumpBtn}
        </div>
      </div>`;

    marker.bindPopup(popupHtml);
    marker.addTo(opsMarkerLayer);
    bounds.push([r.lat, r.lng]);
  });

  if (bounds.length > 0) {
    try { opsLeafletMap.fitBounds(bounds, { padding: [24, 24], maxZoom: 11 }); } catch (e) {}
  }
}

function renderPermitPipeline(pipeline) {
  const container = document.getElementById('ops-permit-pipeline-list');
  if (!container) return;
  container.innerHTML = pipeline.map(item => {
    const tot = Math.max(1, item.total);
    const pctApp = Math.round((item.approved / tot) * 100);
    const pctSub = Math.round((item.submitted / tot) * 100);
    const pctIss = Math.round((item.issue / tot) * 100);
    const activeRing = opsActivePermitPipelineKey === item.key ? 'ring-2 ring-orange-500 bg-orange-500/5' : '';

    return `
      <div onclick="togglePermitPipelineFilter('${item.key}')" class="p-3 rounded-xl border border-slate-200/80 hover:border-orange-400/60 cursor-pointer transition ${activeRing}">
        <div class="flex items-center justify-between text-xs mb-1.5">
          <span class="font-semibold text-slate-800">${_opsEsc(item.label)}</span>
          <div class="flex items-center gap-2 text-[11px]">
            <span class="text-emerald-500 font-bold">ผ่าน ${item.approved}</span>
            <span class="text-amber-500 font-semibold">ยื่น ${item.submitted}</span>
            ${item.issue > 0 ? `<span class="text-rose-500 font-bold">แก้ ${item.issue}</span>` : ''}
            <span class="text-slate-400">รอ ${item.pending}</span>
          </div>
        </div>
        <div class="w-full h-2 rounded-full bg-slate-200/50 overflow-hidden flex">
          <div style="width:${pctApp}%" class="bg-emerald-500 h-full"></div>
          <div style="width:${pctSub}%" class="bg-amber-400 h-full"></div>
          <div style="width:${pctIss}%" class="bg-rose-500 h-full"></div>
        </div>
      </div>`;
  }).join('');
}

function togglePermitPipelineFilter(key) {
  opsActivePermitPipelineKey = (opsActivePermitPipelineKey === key) ? null : key;
  renderPermitPipeline(opsPermitData?.pipeline || []);
  renderPermitTable();
  renderThailandGpsMap();
}

function clearPermitStageFilter() {
  opsActivePermitPipelineKey = null;
  const s = document.getElementById('ops-permit-stage-filter');
  if (s) s.value = 'ALL';
  renderPermitPipeline(opsPermitData?.pipeline || []);
  renderPermitTable();
  renderThailandGpsMap();
}

function _permitBadge(shortLabel, pObj) {
  const st = pObj?.status || 'PENDING';
  const txt = pObj?.detail || pObj?.text || '-';
  let cls = 'bg-slate-200/60 text-slate-500';
  if (st === 'APPROVED') cls = 'bg-emerald-500/20 text-emerald-500 border border-emerald-500/30 font-bold';
  else if (st === 'SUBMITTED') cls = 'bg-amber-500/20 text-amber-500 border border-amber-500/30 font-semibold';
  else if (st === 'ISSUE') cls = 'bg-rose-500/20 text-rose-500 border border-rose-500/30 font-bold';
  return `<span title="${_opsEsc(shortLabel + ': ' + txt)}" class="inline-block px-1.5 py-0.5 rounded text-[10px] ${cls}">${shortLabel}</span>`;
}

function renderPermitTable() {
  const tbody = document.getElementById('ops-permit-tbody');
  if (!tbody) return;
  const rows = _getPermitFilteredRows();
  const cntEl = document.getElementById('ops-permit-shown-count');
  if (cntEl) cntEl.innerText = rows.length;
  if (opsLeafletMap) renderThailandGpsMap();

  if (rows.length === 0) {
    tbody.innerHTML = `<tr><td colspan="7" class="py-8 text-center text-slate-400">ไม่พบข้อมูลไซต์ตามเงื่อนไขที่เลือก</td></tr>`;
    return;
  }

  tbody.innerHTML = rows.map((r, idx) => {
    const gpsLink = (r.lat !== null && r.lng !== null)
      ? `<a href="https://www.google.com/maps?q=${r.lat},${r.lng}" target="_blank" class="inline-flex items-center gap-1 text-sky-500 hover:underline font-medium text-[11px]">📍 เปิดแผนที่</a>`
      : `<span class="text-[10px] text-slate-400">ไม่มีพิกัด</span>`;

    const phoneHtml = r.contact_phone && r.contact_phone !== '-'
      ? `<a href="tel:${_opsEsc(r.contact_phone.replace(/[^0-9+]/g, ''))}" class="text-sky-500 hover:underline font-mono text-[11px] block">${_opsEsc(r.contact_phone)}</a>`
      : `<span class="text-slate-400 text-[11px]">-</span>`;

    const passId = `amr-p-${idx}`;
    const amrHtml = (r.amr_user || r.amr_pass)
      ? `<div class="space-y-0.5 font-mono text-[10px]">
          <div class="flex items-center gap-1">
            <span class="text-slate-500">U:</span>
            <span class="font-semibold text-slate-800">${_opsEsc(r.amr_user || '-')}</span>
            ${r.amr_user ? `<button type="button" onclick="_opsCopyText('${_opsEsc(r.amr_user)}','AMR User')" class="text-slate-400 hover:text-orange-500" title="คัดลอก User">📋</button>` : ''}
          </div>
          <div class="flex items-center gap-1">
            <span class="text-slate-500">P:</span>
            <span id="${passId}" data-shown="0" class="text-amber-500 font-semibold">${r.amr_pass ? '••••••••' : '-'}</span>
            ${r.amr_pass ? `<button type="button" onclick="_opsToggleAmrPass('${passId}','${_opsEsc(r.amr_pass)}')" class="text-slate-400 hover:text-sky-500" title="แสดง/ซ่อนรหัส">👁️</button><button type="button" onclick="_opsCopyText('${_opsEsc(r.amr_pass)}','AMR Pass')" class="text-slate-400 hover:text-orange-500" title="คัดลอกรหัส">📋</button>` : ''}
          </div>
        </div>`
      : `<span class="text-slate-400 text-[11px]">-</span>`;

    const pvsystHtml = (r.pvsyst_pr || r.pvsyst_yield)
      ? `<div class="text-[11px]"><span class="font-bold text-orange-500">${r.pvsyst_pr ? r.pvsyst_pr + '%' : '-'}</span><div class="text-[10px] text-slate-400">${r.pvsyst_yield ? Math.round(r.pvsyst_yield).toLocaleString() + ' kWh' : '-'}</div></div>`
      : `<span class="text-slate-400 text-[11px]">-</span>`;

    const badges = [
      _permitBadge('โฉนด', r.permits?.deed),
      _permitBadge('ที่ดิน', r.permits?.land_use),
      _permitBadge('แบบ', r.permits?.drawing),
      _permitBadge('อ.1', r.permits?.o1),
      _permitBadge('รง.4', r.permits?.rorngor4),
      _permitBadge('พค.2', r.permits?.porkor2),
      _permitBadge('ขนานไฟ', r.permits?.parallel),
      _permitBadge('ERC', r.permits?.erc),
    ].join(' ');

    return `
      <tr class="hover:bg-slate-50/70 transition">
        <td class="py-2.5 px-3">
          <div class="font-semibold text-slate-900">${_opsEsc(r.name)}</div>
          <div class="text-[10px] text-slate-400 flex flex-wrap gap-1.5 mt-0.5">
            <span class="px-1.5 py-0.2 rounded bg-slate-200/60 text-slate-600 font-semibold">${_opsEsc(r.lot)}</span>
            <span>${r.dc_kwp} kWp</span>
            <span>• ${_opsEsc(r.contractor)}</span>
            ${r.investor !== '-' ? `<span>• ${_opsEsc(r.investor)}</span>` : ''}
          </div>
        </td>
        <td class="py-2.5 px-3">
          <div class="font-medium text-slate-800">${_opsEsc(r.province)}</div>
          <div>${gpsLink}</div>
        </td>
        <td class="py-2.5 px-3">
          <div class="text-slate-800 font-medium text-[11px]">${_opsEsc(r.contact_name)}</div>
          ${phoneHtml}
        </td>
        <td class="py-2.5 px-3">${amrHtml}</td>
        <td class="py-2.5 px-3">${pvsystHtml}</td>
        <td class="py-2.5 px-3">
          <div class="flex flex-wrap gap-1">${badges}</div>
          ${r.permits?.o1?.text && r.permits.o1.text !== '-' ? `<div class="text-[10px] text-slate-400 mt-1 truncate max-w-[260px]" title="${_opsEsc(r.permits.o1.detail || r.permits.o1.text)}">อ.1: ${_opsEsc(r.permits.o1.text)}</div>` : ''}
        </td>
        <td class="py-2.5 px-2 text-right">
          ${r.project_id ? `<button onclick="_opsJumpToProject('${_opsEsc(r.project_id)}')" class="px-2.5 py-1 rounded-lg bg-orange-500/15 hover:bg-orange-500 text-orange-500 hover:text-white text-[11px] font-semibold transition">S-Curve</button>` : '<span class="text-slate-400">-</span>'}
        </td>
      </tr>`;
  }).join('');
}

// =========================================================================
// 2. NTP CONTRACT & EXPIRY RADAR
// =========================================================================
async function loadNtpRadarTab(forceReload = false) {
  const includeCc = document.getElementById('ops-ntp-include-cc')?.checked || false;
  if (!opsNtpData || forceReload || opsNtpData.include_cc !== includeCc) {
    try {
      const res = await fetch(`/api/ops/ntp-radar?include_cc=${includeCc}&t=${Date.now()}`);
      if (!res.ok) throw new Error('HTTP ' + res.status);
      opsNtpData = await res.json();
    } catch (err) {
      if (typeof showToast === 'function') showToast('โหลดข้อมูล NTP ไม่สำเร็จ: ' + err.message, 'error');
      return;
    }
  }

  const d = opsNtpData;
  const s = d.summary || {};
  const setTxt = (id, v) => { const e = document.getElementById(id); if (e) e.innerText = v; };

  setTxt('ops-ntp-synced-at', d.synced_at || '-');
  setTxt('ops-ntp-kpi-expired', s.expired_active ?? 0);
  setTxt('ops-ntp-kpi-expired-mwp', `${s.expired_active_mwp ?? 0} MWp (ต้องเร่งปิดงาน)`);
  setTxt('ops-ntp-kpi-soon', s.expiring_soon ?? 0);
  setTxt('ops-ntp-kpi-active', s.active_on_time ?? 0);
  setTxt('ops-ntp-kpi-unsigned', s.unsigned ?? 0);
  setTxt('ops-ntp-kpi-done', s.completed_energized ?? 0);

  if (!includeCc) _opsUpdateNtpSidebarBadge(s.expired_active ?? 0);
  _opsPopulateSelect('ops-ntp-lot-filter', d.lots || [], 'ทุก Lot');

  renderNtpLotChart(d.lot_breakdown || []);
  renderNtpTable();
}

function setNtpStateFilter(stateCode) {
  const sel = document.getElementById('ops-ntp-state-filter');
  if (sel) {
    sel.value = (sel.value === stateCode) ? 'ALL' : stateCode;
  }
  renderNtpTable();
}

function renderNtpLotChart(breakdown) {
  const el = document.getElementById('ops-ntp-lot-chart');
  if (!el || typeof ApexCharts === 'undefined') return;
  const colors = typeof getCyChartColors === 'function' ? getCyChartColors() : { mode: 'dark', foreColor: '#a1a1aa', gridColor: 'rgba(255,255,255,0.07)' };

  const cats = breakdown.map(b => b.lot);
  const series = [
    { name: 'หมดอายุ (ยังไม่เสร็จ)', data: breakdown.map(b => b.EXPIRED_ACTIVE || 0) },
    { name: 'ใกล้หมดอายุ ≤30 วัน', data: breakdown.map(b => b.EXPIRING_SOON || 0) },
    { name: 'อยู่ในสัญญา', data: breakdown.map(b => b.ACTIVE_ON_TIME || 0) },
    { name: 'ยังไม่เซ็น NTP', data: breakdown.map(b => b.UNSIGNED || 0) },
    { name: 'จ่ายไฟ/เสร็จแล้ว', data: breakdown.map(b => b.COMPLETED_ENERGIZED || 0) },
  ];

  if (opsNtpChart) {
    try { opsNtpChart.destroy(); } catch (e) {}
    opsNtpChart = null;
  }

  opsNtpChart = new ApexCharts(el, {
    series: series,
    chart: {
      type: 'bar',
      height: 245,
      stacked: true,
      background: 'transparent',
      foreColor: colors.foreColor,
      toolbar: { show: false },
      fontFamily: 'Prompt, Inter, sans-serif'
    },
    colors: ['#f43f5e', '#f59e0b', '#38bdf8', '#64748b', '#22c55e'],
    plotOptions: { bar: { borderRadius: 4, columnWidth: '48%' } },
    xaxis: { categories: cats },
    yaxis: { title: { text: 'จำนวนโครงการ' } },
    grid: { borderColor: colors.gridColor },
    legend: { position: 'top', fontSize: '11px' },
    tooltip: { theme: colors.mode },
    dataLabels: { enabled: true, style: { fontSize: '10px' } }
  });
  opsNtpChart.render();
}

function renderNtpTable() {
  const tbody = document.getElementById('ops-ntp-tbody');
  if (!tbody || !opsNtpData) return;
  const q = (document.getElementById('ops-ntp-search')?.value || '').trim().toLowerCase();
  const lotF = document.getElementById('ops-ntp-lot-filter')?.value || 'ALL';
  const stF = document.getElementById('ops-ntp-state-filter')?.value || 'ALL';

  const rows = (opsNtpData.rows || []).filter(r => {
    if (lotF !== 'ALL' && r.lot !== lotF) return false;
    if (stF !== 'ALL' && r.ntp_state !== stF) return false;
    if (q) {
      const hay = `${r.name} ${r.lot} ${r.notes} ${r.ntp_state_th}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const cntEl = document.getElementById('ops-ntp-shown-count');
  if (cntEl) cntEl.innerText = rows.length;

  if (rows.length === 0) {
    tbody.innerHTML = `<tr><td colspan="9" class="py-8 text-center text-slate-400">ไม่พบรายการสัญญา NTP ตามตัวกรองนี้</td></tr>`;
    return;
  }

  tbody.innerHTML = rows.map(r => {
    let badgeHtml = '';
    if (r.ntp_state === 'EXPIRED_ACTIVE') {
      const overTxt = r.days_remaining !== null && r.days_remaining < 0 ? `เกิน ${Math.abs(r.days_remaining)} วัน` : 'Expired';
      badgeHtml = `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-rose-500/20 text-rose-500 border border-rose-500/30">🚨 ${overTxt}</span>`;
    } else if (r.ntp_state === 'EXPIRING_SOON') {
      badgeHtml = `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-amber-500/20 text-amber-500 border border-amber-500/30">⏳ เหลือ ${r.days_remaining} วัน</span>`;
    } else if (r.ntp_state === 'COMPLETED_ENERGIZED') {
      badgeHtml = `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-emerald-500/20 text-emerald-500 border border-emerald-500/30">✅ จ่ายไฟแล้ว</span>`;
    } else if (r.ntp_state === 'UNSIGNED') {
      badgeHtml = `<span class="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-slate-500/20 text-slate-400">⚪ ยังไม่เซ็น</span>`;
    } else {
      const remTxt = r.days_remaining !== null ? `เหลือ ${r.days_remaining} วัน` : 'ปกติ';
      badgeHtml = `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-sky-500/20 text-sky-500 border border-sky-500/30">🟢 ${remTxt}</span>`;
    }

    const barColor = r.actual_progress_pct >= 95 ? 'bg-emerald-500' : (r.actual_progress_pct >= 70 ? 'bg-sky-500' : 'bg-orange-500');
    return `
      <tr class="hover:bg-slate-50/70 transition">
        <td class="py-2.5 px-3">
          <div class="font-semibold text-slate-900">${_opsEsc(r.name)}</div>
          <span class="text-[10px] px-1.5 py-0.2 rounded bg-slate-200/60 text-slate-600 font-semibold">${_opsEsc(r.lot)}</span>
        </td>
        <td class="py-2.5 px-3 text-right font-mono">${r.capacity_kwp}</td>
        <td class="py-2.5 px-3 font-mono text-[11px]">${_opsEsc(r.sign_date)}</td>
        <td class="py-2.5 px-3 text-center font-mono">${r.duration_days || '-'}</td>
        <td class="py-2.5 px-3 font-mono text-[11px] font-semibold">${_opsEsc(r.expire_date)}</td>
        <td class="py-2.5 px-3">${badgeHtml}</td>
        <td class="py-2.5 px-3">
          <div class="flex items-center gap-2">
            <div class="w-16 h-1.5 rounded-full bg-slate-200/60 overflow-hidden">
              <div class="h-full ${barColor}" style="width:${Math.min(100, r.actual_progress_pct)}%"></div>
            </div>
            <span class="font-mono font-bold text-[11px]">${r.actual_progress_pct}%</span>
          </div>
        </td>
        <td class="py-2.5 px-3 text-[11px] text-slate-500 max-w-[200px] truncate" title="${_opsEsc(r.notes)}">${_opsEsc(r.notes || '-')}</td>
        <td class="py-2.5 px-2 text-right">
          ${r.project_id ? `<button onclick="_opsJumpToProject('${_opsEsc(r.project_id)}')" class="px-2.5 py-1 rounded-lg bg-orange-500/15 hover:bg-orange-500 text-orange-500 hover:text-white text-[11px] font-semibold transition">S-Curve</button>` : '-'}
        </td>
      </tr>`;
  }).join('');
}

// =========================================================================
// 3. EQUIPMENT READINESS 10-CATEGORY MATRIX, CARPORT & PANEL STOCK
// =========================================================================
async function loadEquipmentTab(forceReload = false) {
  const includeCc = document.getElementById('ops-eq-include-cc')?.checked || false;
  if (!opsEquipData || forceReload || opsEquipData.include_cc !== includeCc) {
    try {
      const res = await fetch(`/api/ops/equipment?include_cc=${includeCc}&t=${Date.now()}`);
      if (!res.ok) throw new Error('HTTP ' + res.status);
      opsEquipData = await res.json();
    } catch (err) {
      if (typeof showToast === 'function') showToast('โหลดข้อมูลอุปกรณ์ไม่สำเร็จ: ' + err.message, 'error');
      return;
    }
  }

  const d = opsEquipData;
  const s = d.summary || {};
  const setTxt = (id, v) => { const e = document.getElementById(id); if (e) e.innerText = v; };

  setTxt('ops-eq-synced-at', d.synced_at || '-');
  setTxt('ops-eq-kpi-avg', `${s.avg_readiness_pct ?? 0}%`);
  setTxt('ops-eq-kpi-ready', `พร้อมครบ 100% จำนวน ${s.fully_ready_sites ?? 0}/${s.total_sites ?? 0} ไซต์ (เทียบ Progress แล้ว)`);
  setTxt('ops-eq-kpi-bottleneck', s.bottleneck_label || '-');
  setTxt('ops-eq-kpi-bottleneck-sub', `ขาดของจริง (Progress 0%) จำนวน ${s.bottleneck_pending ?? 0} ไซต์`);
  setTxt('ops-eq-kpi-carport', `${s.carport_delivered ?? 0} / ${s.carport_total ?? 0}`);
  setTxt('ops-eq-kpi-carport-sub', `รอผลิต/จัดส่ง ${s.carport_pending ?? 0} ไซต์`);
  setTxt('ops-eq-kpi-panels', Number(s.panel_stock_total || 0).toLocaleString());
  setTxt('ops-eq-kpi-invhouse', `${s.inv_house_delivered ?? 0} / ${s.inv_house_total ?? 0}`);

  _opsPopulateSelect('ops-eq-lot-filter', d.filters?.lots || [], 'ทุก Lot');

  renderEquipmentCategoryCards(d.category_stats || []);
  renderEquipmentMatrixTable();
  renderCarportTable();
  renderPanelStockView(d.panel_stock || {});
  renderInvHouseTable(d.inv_house_rows || []);
}

function switchEquipmentSubView(view) {
  opsCurrentEquipSubView = view;
  ['matrix', 'carport', 'panels', 'invhouse'].forEach(v => {
    const el = document.getElementById(`eq-subview-${v}`);
    const btn = document.getElementById(`eq-subbtn-${v}`);
    if (el) el.classList.toggle('hidden', v !== view);
    if (btn) {
      if (v === view) {
        btn.className = 'px-4 py-2 rounded-xl text-xs font-bold bg-[#e8491d] text-white shadow-xs transition';
      } else {
        btn.className = 'px-4 py-2 rounded-xl text-xs font-semibold bg-white border border-slate-200 text-slate-600 hover:bg-slate-50 transition';
      }
    }
  });
}

function selectEquipmentMissingCategory(catKey) {
  const sel = document.getElementById('ops-eq-missing-filter');
  if (!sel) return;
  sel.value = (sel.value === catKey) ? 'ALL' : catKey;
  renderEquipmentMatrixTable();
}

function renderEquipmentCategoryCards(stats) {
  const el = document.getElementById('ops-eq-cat-cards');
  if (!el) return;
  el.innerHTML = stats.map(c => {
    const color = c.ready_pct >= 95 ? 'text-emerald-500' : (c.ready_pct >= 80 ? 'text-sky-500' : 'text-amber-500');
    const tip = `${c.label}: ลงแท็บอุปกรณ์ ${c.sheet_onsite || 0} | ติดตั้งแล้วจาก Progress ${c.inferred_onsite || 0} | ขาดของจริง ${c.pending} (คลิกเพื่อกรองไซต์ที่ขาดจริง)`;
    return `
      <div onclick="selectEquipmentMissingCategory('${c.key}')" title="${_opsEsc(tip)}" class="bg-white rounded-xl border border-slate-200/80 p-2.5 hover:border-orange-500/60 cursor-pointer transition text-center">
        <div class="text-[10px] font-semibold text-slate-500 truncate">${_opsEsc(c.label)}</div>
        <div class="text-base font-extrabold ${color} mt-0.5">${c.ready_pct}%</div>
        <div class="text-[10px] text-slate-400">พร้อม ${c.onsite} | <span class="${c.pending > 0 ? 'text-rose-500 font-bold' : 'text-emerald-500'}">ขาด ${c.pending}</span></div>
      </div>`;
  }).join('');
}

function _eqDot(catObj) {
  const st = catObj?.status || 'NA';
  const tip = `${catObj?.label || ''}: ${catObj?.note || '-'}`;
  if (st === 'ONSITE') {
    return `<span title="${_opsEsc(tip)}" class="inline-flex items-center justify-center w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-500 text-[10px] font-bold">✓</span>`;
  }
  if (st === 'INFERRED_ONSITE') {
    return `<span title="${_opsEsc(tip)}" class="inline-flex items-center justify-center w-5 h-5 rounded-full bg-sky-500/20 text-sky-400 border border-sky-400/40 text-[10px] font-bold">✓</span>`;
  }
  if (st === 'PENDING') {
    return `<span title="${_opsEsc(tip)}" class="inline-flex items-center justify-center w-5 h-5 rounded-full bg-amber-500/25 text-amber-400 text-[10px] font-bold">•</span>`;
  }
  return `<span title="${_opsEsc(tip)}" class="inline-flex items-center justify-center w-5 h-5 rounded-full text-slate-400/50 text-[10px]">-</span>`;
}

function renderEquipmentMatrixTable() {
  const tbody = document.getElementById('ops-eq-tbody');
  if (!tbody || !opsEquipData) return;
  const q = (document.getElementById('ops-eq-search')?.value || '').trim().toLowerCase();
  const lotF = document.getElementById('ops-eq-lot-filter')?.value || 'ALL';
  const missF = document.getElementById('ops-eq-missing-filter')?.value || 'ALL';

  const rows = (opsEquipData.equipment_rows || []).filter(r => {
    if (lotF !== 'ALL' && r.lot !== lotF) return false;
    if (missF === 'NOT_READY' && r.readiness_pct >= 100) return false;
    if (missF === 'UNCLAIMED' && !(r.inferred_count > 0)) return false;
    if (missF !== 'ALL' && missF !== 'NOT_READY' && missF !== 'UNCLAIMED') {
      if (r.categories?.[missF]?.status !== 'PENDING') return false;
    }
    if (q) {
      const hay = `${r.name} ${r.lot} ${r.contractor} ${r.business_unit}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const cntEl = document.getElementById('ops-eq-shown-count');
  if (cntEl) cntEl.innerText = rows.length;

  if (rows.length === 0) {
    tbody.innerHTML = `<tr><td colspan="13" class="py-8 text-center text-slate-400">ไม่พบรายการไซต์ตามตัวกรองนี้</td></tr>`;
    return;
  }

  const catKeys = ['inv_house', 'mounting', 'pv', 'rsd', 'inverter', 'dc_cable', 'sensor', 'ee_panel', 'transformer', 'ctpt'];
  tbody.innerHTML = rows.map(r => {
    const pctColor = r.readiness_pct >= 100 ? 'text-emerald-500' : (r.readiness_pct >= 60 ? 'text-amber-500' : 'text-rose-500');
    const dots = catKeys.map(k => `<td class="py-2 px-1.5 text-center">${_eqDot(r.categories?.[k])}</td>`).join('');
    return `
      <tr class="hover:bg-slate-50/70 transition">
        <td class="py-2 px-2.5">
          <div class="font-semibold text-slate-900">${_opsEsc(r.name)}</div>
          <div class="text-[10px] text-slate-400 flex flex-wrap gap-1.5 mt-0.5">
            <span class="px-1.5 rounded bg-slate-200/60 text-slate-600 font-semibold">${_opsEsc(r.lot)}</span>
            <span>${r.capacity_kwp} kWp</span>
            <span>• ${_opsEsc(r.contractor)}</span>
          </div>
        </td>
        <td class="py-2 px-2 text-center">
          <span class="font-mono font-bold ${pctColor}">${r.readiness_pct}%</span>
          <div class="text-[9px] text-slate-400">${r.onsite_count}/${r.required_count}</div>
        </td>
        ${dots}
        <td class="py-2 px-2 text-right">
          ${r.project_id ? `<button onclick="_opsJumpToProject('${_opsEsc(r.project_id)}')" class="px-2 py-1 rounded-lg bg-orange-500/15 hover:bg-orange-500 text-orange-500 hover:text-white text-[10px] font-semibold transition">ดู</button>` : '-'}
        </td>
      </tr>`;
  }).join('');
}

function renderCarportTable() {
  const tbody = document.getElementById('ops-cp-tbody');
  if (!tbody || !opsEquipData) return;
  const q = (document.getElementById('ops-cp-search')?.value || '').trim().toLowerCase();
  const stF = document.getElementById('ops-cp-status-filter')?.value || 'ALL';

  const rows = (opsEquipData.carport_rows || []).filter(r => {
    if (stF !== 'ALL' && r.status_code !== stF) return false;
    if (q) {
      const hay = `${r.name} ${r.lot} ${r.province} ${r.manufacturer} ${r.mfg_status}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const cntEl = document.getElementById('ops-cp-shown-count');
  if (cntEl) cntEl.innerText = rows.length;

  tbody.innerHTML = rows.map(r => {
    const sizeStr = Object.entries(r.sizes || {}).filter(([, v]) => v > 0).map(([k, v]) => `${k}×${v}`).join(', ') || '-';
    const stBadge = r.status_code === 'DELIVERED'
      ? `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-emerald-500/20 text-emerald-500">✅ ${_opsEsc(r.mfg_status)}</span>`
      : (r.status_code === 'IN_PROGRESS'
        ? `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-amber-500/20 text-amber-500">🚚 ${_opsEsc(r.mfg_status)}</span>`
        : `<span class="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-slate-500/20 text-slate-400">${_opsEsc(r.mfg_status)}</span>`);

    return `
      <tr class="hover:bg-slate-50/70 transition">
        <td class="py-2.5 px-3">
          <div class="font-semibold text-slate-900">${_opsEsc(r.name)}</div>
          <div class="text-[10px] text-slate-400">${_opsEsc(r.lot)} • ${_opsEsc(r.province)}</div>
        </td>
        <td class="py-2.5 px-2 text-right font-mono">
          <div>${r.capacity_kwp}</div>
          <div class="text-[10px] text-slate-400">${r.pv_panels} แผง</div>
        </td>
        <td class="py-2.5 px-2 text-center font-mono text-[11px]">${_opsEsc(sizeStr)}</td>
        <td class="py-2.5 px-2 font-semibold">${_opsEsc(r.manufacturer)}</td>
        <td class="py-2.5 px-2 font-mono text-[11px]">${_opsEsc(r.kpg_plan)}</td>
        <td class="py-2.5 px-2 text-center font-mono">${r.adaptor_qty || '-'}</td>
        <td class="py-2.5 px-3">${stBadge}</td>
      </tr>`;
  }).join('') || `<tr><td colspan="7" class="py-8 text-center text-slate-400">ไม่พบข้อมูล Carport</td></tr>`;
}

function renderPanelStockView(ps) {
  const cardsEl = document.getElementById('ops-panel-stock-cards');
  const sum = ps.summary || {};
  if (cardsEl) {
    const items = [
      { label: 'แผง 715W (มีตอนนี้ / คงเหลือสุทธิ)', avail: sum.available_715 || 0, net: sum.net_balance_715 || 0, color: 'text-sky-500' },
      { label: 'แผง 725W (มีตอนนี้ / คงเหลือสุทธิ)', avail: sum.available_725 || 0, net: sum.net_balance_725 || 0, color: 'text-amber-500' },
      { label: 'แผง 730W (มีตอนนี้ / คงเหลือสุทธิ)', avail: sum.available_730 || 0, net: sum.net_balance_730 || 0, color: 'text-orange-500' },
    ];
    cardsEl.innerHTML = items.map(it => `
      <div class="bg-white rounded-2xl border border-slate-200/80 p-4">
        <div class="text-xs text-slate-500 font-medium">${it.label}</div>
        <div class="flex items-baseline gap-2 mt-1">
          <span class="text-2xl font-extrabold ${it.color}">${Number(it.avail).toLocaleString()}</span>
          <span class="text-xs text-slate-400">แผง</span>
          <span class="ml-auto text-xs font-mono font-bold ${it.net < 0 ? 'text-rose-500' : 'text-emerald-500'}">สุทธิ: ${Number(it.net).toLocaleString()}</span>
        </div>
      </div>`).join('');
  }

  const trTbody = document.getElementById('ops-panel-transfers-tbody');
  if (trTbody) {
    trTbody.innerHTML = (ps.transfers || []).map(t => `
      <tr>
        <td class="py-2 px-2 font-semibold text-slate-900">${_opsEsc(t.source)}</td>
        <td class="py-2 px-2 text-right font-mono">${t.qty_715 || '-'}</td>
        <td class="py-2 px-2 text-right font-mono">${t.qty_730 || '-'}</td>
        <td class="py-2 px-2 text-[11px]"><span class="px-2 py-0.5 rounded bg-amber-500/15 text-amber-500 font-semibold">${_opsEsc(t.destination_note)}</span></td>
      </tr>`).join('') || `<tr><td colspan="4" class="py-6 text-center text-slate-400">ไม่มีรายการโยกย้าย</td></tr>`;
  }

  const alTbody = document.getElementById('ops-panel-alloc-tbody');
  if (alTbody) {
    alTbody.innerHTML = (ps.allocations || []).map(a => `
      <tr>
        <td class="py-2 px-2">
          <div class="font-semibold text-slate-900">${_opsEsc(a.name)}</div>
          <span class="text-[10px] text-slate-400">${_opsEsc(a.lot)} • ${_opsEsc(a.installation_type)}</span>
        </td>
        <td class="py-2 px-2 text-right font-mono">${a.capacity_kwp}</td>
        <td class="py-2 px-2 text-right font-mono">${a.pv_715 || '-'}</td>
        <td class="py-2 px-2 text-right font-mono font-semibold text-orange-500">${a.pv_730 || '-'}</td>
        <td class="py-2 px-2 text-center font-mono">${a.inv_50 || 0} / ${a.inv_125 || 0}</td>
        <td class="py-2 px-2 text-right font-mono">${a.rsd || '-'}</td>
      </tr>`).join('') || `<tr><td colspan="6" class="py-6 text-center text-slate-400">ไม่มีรายการจัดสรร</td></tr>`;
  }
}

function renderInvHouseTable(rows) {
  const tbody = document.getElementById('ops-ih-tbody');
  const cntEl = document.getElementById('ops-ih-shown-count');
  if (cntEl) cntEl.innerText = rows.length;
  if (!tbody) return;

  tbody.innerHTML = rows.map(r => {
    const phone = r.receiver_phone && r.receiver_phone !== '-'
      ? `<a href="tel:${_opsEsc(r.receiver_phone.replace(/[^0-9+]/g, ''))}" class="text-sky-500 hover:underline font-mono text-[11px] block">${_opsEsc(r.receiver_phone)}</a>`
      : '';
    const mapBtn = r.maps_url
      ? `<a href="${_opsEsc(r.maps_url)}" target="_blank" class="text-sky-500 hover:underline text-[11px]">📍 เปิดพิกัด</a>`
      : '';
    const stBadge = r.is_delivered
      ? `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-emerald-500/20 text-emerald-500">✅ ${_opsEsc(r.status)}</span>`
      : `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-amber-500/20 text-amber-500">🚚 ${_opsEsc(r.status)}</span>`;

    return `
      <tr class="hover:bg-slate-50/70 transition">
        <td class="py-2.5 px-3">
          <div class="font-semibold text-slate-900">${_opsEsc(r.name)}</div>
          <div class="text-[10px] text-slate-400">${_opsEsc(r.lot)}</div>
        </td>
        <td class="py-2.5 px-3 font-medium">${_opsEsc(r.house_1)}</td>
        <td class="py-2.5 px-3">
          <div class="font-medium text-slate-800">${_opsEsc(r.receiver_name)}</div>
          ${phone}
        </td>
        <td class="py-2.5 px-3">
          <div class="text-slate-800">${_opsEsc(r.province)}</div>
          ${mapBtn}
        </td>
        <td class="py-2.5 px-3 font-mono text-[11px]">${_opsEsc(r.delivery_round)}</td>
        <td class="py-2.5 px-3">${stBadge}</td>
      </tr>`;
  }).join('') || `<tr><td colspan="6" class="py-8 text-center text-slate-400">ไม่มีข้อมูล Inverter House</td></tr>`;
}

// Theme change hook from app.js toggleTheme()
function onOpsThemeChanged() {
  if (opsLeafletMap) {
    opsLeafletMap.invalidateSize();
  }
  if (currentTab === 'ntp' && opsNtpData) {
    renderNtpLotChart(opsNtpData.lot_breakdown || []);
  }
}

window.loadPermitMapTab = loadPermitMapTab;
window.loadNtpRadarTab = loadNtpRadarTab;
window.loadEquipmentTab = loadEquipmentTab;
window.refreshOpsIntelAll = refreshOpsIntelAll;
window.togglePermitPipelineFilter = togglePermitPipelineFilter;
window.clearPermitStageFilter = clearPermitStageFilter;
window.renderPermitTable = renderPermitTable;
window.setNtpStateFilter = setNtpStateFilter;
window.renderNtpTable = renderNtpTable;
window.switchEquipmentSubView = switchEquipmentSubView;
window.selectEquipmentMissingCategory = selectEquipmentMissingCategory;
window.renderEquipmentMatrixTable = renderEquipmentMatrixTable;
window.renderCarportTable = renderCarportTable;
window.onOpsThemeChanged = onOpsThemeChanged;
window._opsJumpToProject = _opsJumpToProject;
window._opsCopyText = _opsCopyText;
window._opsToggleAmrPass = _opsToggleAmrPass;
