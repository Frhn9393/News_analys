/* ============================================================================
   XAUUSD Macro Workstation — 4-Pillar Client Controller (Bahasa Indonesia)
   ============================================================================ */

"use strict";

const JOURNAL_STORAGE_KEY = "xauusd_calibration_journal_v1";
const PRERELEASE_STORAGE_KEY = "xauusd_prerelease_pillars_v1";
const AUTO_TELEGRAM_STORAGE_KEY = "xauusd_auto_telegram_v1";
const AUTO_WATCH_STORAGE_KEY = "xauusd_auto_watch_v1";
const FOCUS_OUTPUT_STORAGE_KEY = "xauusd_focus_output_v1";
const SOUND_ENABLED_STORAGE_KEY = "xauusd_sound_enabled_v1";
const LIVE_HANDLED_KEYS_STORAGE_KEY = "xauusd_live_handled_keys_v1";
const UNEXPORTED_JOURNAL_STORAGE_KEY = "xauusd_unexported_journal_count_v1";
const POST_15M_CONFLICT_NOTE =
  "Setelah 15 menit, jika 4/4 checklist (DXY, US10Y, Spread, Candle M5) searah dengan Skor Akhir, pertimbangkan entry pullback FVG dengan 50% risiko normal.";
const THIRTY_DAYS_MS = 30 * 24 * 60 * 60 * 1000;

const REGIME_SHORT_LABELS = {
  NORMAL: "Normal",
  HAWKISH_FED: "Hawkish Fed",
  DOVISH_FED: "Dovish Fed",
  GEOPOLITICAL_RISK: "Geopolitik",
  THIN_LIQUIDITY: "Likuiditas Tipis",
};

const TRADINGVIEW_LINKS = [
  { match: "dxy", label: "DXY ↗", url: "https://www.tradingview.com/chart/?symbol=TVC%3ADXY" },
  { match: "us10y", label: "US10Y ↗", url: "https://www.tradingview.com/chart/?symbol=TVC%3AUS10Y" },
  { match: "candle m5", label: "XAUUSD ↗", url: "https://www.tradingview.com/chart/?symbol=OANDA%3AXAUUSD" },
];

const PILLAR_ICONS = {
  LABOR: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>`,
  CPI_PPI: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/></svg>`,
  PCE: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 22h18"/><path d="M6 18v-7"/><path d="M10 18v-7"/><path d="M14 18v-7"/><path d="M18 18v-7"/><path d="M12 2 2 7h20L12 2z"/></svg>`,
  GROWTH: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="22 7 13.5 15.5 8.5 10.5 2 17"/><polyline points="16 7 22 7 22 13"/></svg>`,
};

const PILLAR_TINTS = {
  LABOR: "rgba(56, 189, 248, 0.13)",
  CPI_PPI: "rgba(251, 146, 60, 0.13)",
  PCE: "rgba(167, 139, 250, 0.14)",
  GROWTH: "rgba(45, 212, 191, 0.13)",
};

const state = {
  health: null,
  metadata: null, // from /api/bundles
  pillarsMeta: null, // from /api/pillars
  usdSchedule: null,
  radarData: null,
  radarCurrency: "ALL",
  evalMode: "pillar", // "pillar" | "simultaneous" | "single"
  activePillarKey: "LABOR",
  activeBundleKey: "NFP_BUNDLE",
  activeRegimeKey: "NORMAL",
  prereleaseStore: {}, // { [pillarKey]: { [indKey]: { stance: 'hawkish'|'neutral'|'dovish'|'', note: '', manual: boolean } } }
  lastScorePayload: null,
  lastScoreResponse: null,
  autoTelegramPref: false,
  autoWatchEnabled: true,
  focusOutputEnabled: false,
  soundEnabled: true,
  manualDirty: false,
  userPickedBundle: false,
  userPickedRegime: false,
  liveWatchData: null,
  livePollTimer: null,
  liveCountdownTimer: null,
  liveTargetReleaseMs: null,
  qualAlertReleaseMs: null,
  qualAlertMetaBase: "",
  liveHandledKeys: new Set(),
  autoLeadingData: null,
  journalRows: [],
  unexportedJournalCount: 0,
  pendingTelegramMode: "score",
  thresholdTimer: null,
  thresholdReqSeq: 0,
};

// ============================================================================
// Utilitas DOM, Escaping & Toast
// ============================================================================
function $(id) {
  return document.getElementById(id);
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function showToast(message, type = "info", durationMs = 4000) {
  const region = $("toast-region");
  if (!region) return;
  const el = document.createElement("div");
  el.className = `toast toast-${type}`;
  el.textContent = message;
  region.appendChild(el);
  window.setTimeout(() => el.remove(), durationMs);
}

async function apiFetchJson(url, options = {}) {
  const response = await fetch(url, options);
  const text = await response.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text || `HTTP ${response.status}` };
  }
  if (!response.ok) {
    const err = new Error(
      typeof data?.detail === "string"
        ? data.detail
        : data?.detail?.message || `Permintaan gagal (HTTP ${response.status})`
    );
    err.status = response.status;
    err.payload = data;
    throw err;
  }
  return data;
}

// ============================================================================
// Jam Live WIB & ET (EST/EDT otomatis)
// ============================================================================
function normalizeColonTime(text) {
  return String(text ?? "").replace(/(\d{2})\.(\d{2})\.(\d{2})/g, "$1:$2:$3");
}

function startDualClock() {
  const fmtWib = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta",
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  });
  const fmtEt = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
    timeZoneName: "short",
  });
  const tick = () => {
    const now = new Date();
    $("clock-wib").textContent = normalizeColonTime(fmtWib.format(now));
    $("clock-et").textContent = normalizeColonTime(fmtEt.format(now));
  };
  tick();
  window.setInterval(tick, 1000);
}

// ============================================================================
// Navigasi 4 Tab Aksesibel (Keyboard Arrow + Focus)
// ============================================================================
const TAB_MAP = [
  { tabId: "tab-workstation", panelId: "panel-workstation" },
  { tabId: "tab-usd-schedule", panelId: "panel-usd-schedule" },
  { tabId: "tab-nonusd-radar", panelId: "panel-nonusd-radar" },
  { tabId: "tab-journal", panelId: "panel-journal" },
];

function activateTab(targetTabId, { moveFocus = false } = {}) {
  for (const item of TAB_MAP) {
    const tab = $(item.tabId);
    const panel = $(item.panelId);
    const isSelected = item.tabId === targetTabId;
    tab.setAttribute("aria-selected", String(isSelected));
    tab.tabIndex = isSelected ? 0 : -1;
    panel.hidden = !isSelected;
    if (isSelected) {
      tab.scrollIntoView({ block: "nearest", inline: "nearest" });
      if (moveFocus) tab.focus();
    }
  }
  if (targetTabId === "tab-usd-schedule" && !state.usdSchedule) {
    loadUsdSchedule(false);
  } else if (targetTabId === "tab-nonusd-radar" && !state.radarData) {
    loadNonUsdRadar(false);
  }
}

function initTabs() {
  const tabs = TAB_MAP.map((t) => $(t.tabId));
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => activateTab(tab.id));
    tab.addEventListener("keydown", (event) => {
      let nextIdx = null;
      if (event.key === "ArrowRight") nextIdx = (index + 1) % tabs.length;
      else if (event.key === "ArrowLeft") nextIdx = (index - 1 + tabs.length) % tabs.length;
      else if (event.key === "Home") nextIdx = 0;
      else if (event.key === "End") nextIdx = tabs.length - 1;
      if (nextIdx !== null) {
        event.preventDefault();
        activateTab(tabs[nextIdx].id, { moveFocus: true });
      }
    });
  });
}

function initDialogClosedByFallback() {
  if ("closedBy" in HTMLDialogElement.prototype) return;
  const isOutside = (e, dialog) => {
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
    let pressedOutside = false;
    dialog.addEventListener("pointerdown", (e) => {
      pressedOutside = isOutside(e, dialog);
    });
    dialog.addEventListener("pointerup", (e) => {
      if (pressedOutside && isOutside(e, dialog)) dialog.close("");
    });
  }
}

// ============================================================================
// Helper Pencarian Metadata
// ============================================================================
function findPillarSpec(pillarKey) {
  return state.pillarsMeta?.pillars.find((p) => p.key === pillarKey) || null;
}

function findBundleSpec(bundleKey) {
  return state.metadata?.bundles.find((b) => b.key === bundleKey) || null;
}

function findIndicatorSpec(indKey) {
  return state.metadata?.indicators.find((i) => i.key === indKey) || null;
}

function findRegimeSpec(regimeKey) {
  return state.metadata?.regimes.find((r) => r.key === regimeKey) || null;
}

function getPillarForBundle(bundleKey) {
  return state.pillarsMeta?.bundle_to_pillar?.[bundleKey] || null;
}

// ============================================================================
// Persistensi & Auto-Hint Data Pendukung Pra-Rilis (Tahap 1)
// ============================================================================
function loadPrereleaseStore() {
  try {
    const raw = window.localStorage.getItem(PRERELEASE_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : {};
    state.prereleaseStore = parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    state.prereleaseStore = {};
  }
}

function savePrereleaseStore() {
  try {
    window.localStorage.setItem(PRERELEASE_STORAGE_KEY, JSON.stringify(state.prereleaseStore));
  } catch {
    // Abaikan kuota penuh
  }
}

function findRecentJournalResultForBundle(bundleKey) {
  const bSpec = findBundleSpec(bundleKey);
  if (!bSpec || !state.journalRows.length) return null;
  const nowMs = Date.now();
  for (const row of state.journalRows) {
    if (String(row.Bundle_Name || "").trim() !== bSpec.display_name) continue;
    const rawWib = String(row.Timestamp_WIB || "").replace(" WIB", "").replace(" ", "T");
    const parsedMs = Date.parse(`${rawWib}+07:00`);
    if (!Number.isNaN(parsedMs) && nowMs - parsedMs > THIRTY_DAYS_MS) continue;
    const bias = String(row.Signal_Bias || "");
    const score = String(row.Final_Composite || "");
    let stance = "neutral";
    if (bias.includes("BEARISH")) stance = "hawkish";
    else if (bias.includes("BULLISH")) stance = "dovish";
    return {
      stance,
      note: `Jurnal (${row.Timestamp_WIB?.slice(0, 10) || "baru"}): Skor ${score} — ${bias.split(" (")[0]}`,
      badge: "Auto Jurnal (30h)",
    };
  }
  return null;
}

function getAutoHintForLeadingIndicator(indSpec) {
  if (!indSpec.auto_source) return null;
  if (indSpec.auto_source === "schedule:adp") {
    const adp = state.usdSchedule?.adp_hint;
    if (!adp) return null;
    const note = `ADP: Akt ${adp.actual_raw} vs Fcst ${adp.forecast_raw} (Prev ${adp.previous_raw})`;
    return { stance: "", note, badge: "Auto Jadwal" };
  }
  if (indSpec.auto_source.startsWith("journal:")) {
    const bundleKey = indSpec.auto_source.split(":")[1];
    return findRecentJournalResultForBundle(bundleKey);
  }
  return null;
}

function getIndicatorSelection(pillarKey, indSpec) {
  const saved = state.prereleaseStore?.[pillarKey]?.[indSpec.key];
  const autoHint = getAutoHintForLeadingIndicator(indSpec);
  if (saved && saved.manual) {
    return {
      stance: saved.stance || "",
      note: saved.note || "",
      autoBadge: null,
    };
  }
  if (saved && saved.autoSource === "KALENDER") {
    return {
      stance: saved.stance || "",
      note: saved.note || "",
      autoBadge: "Auto-Kalender",
    };
  }
  if (autoHint) {
    return {
      stance: saved?.stance || autoHint.stance || "",
      note: saved?.note || autoHint.note || "",
      autoBadge: autoHint.badge,
    };
  }
  return {
    stance: saved?.stance || "",
    note: saved?.note || "",
    autoBadge: null,
  };
}

function applyAutoLeadingIndicators(indicatorsList, { overwriteManual = false } = {}) {
  if (!Array.isArray(indicatorsList) || !indicatorsList.length) return 0;
  let appliedCount = 0;
  for (const item of indicatorsList) {
    const pKey = item.pillar;
    const indId = item.indicator_id;
    if (!pKey || !indId) continue;
    if (!state.prereleaseStore[pKey]) state.prereleaseStore[pKey] = {};
    const existing = state.prereleaseStore[pKey][indId];
    if (existing && existing.manual && !overwriteManual) {
      continue; // Non-destruktif: jangan timpa pilihan manual pengguna
    }
    const mappedStance =
      item.bias === "HAWKISH"
        ? "hawkish"
        : item.bias === "DOVISH"
        ? "dovish"
        : "neutral";
    state.prereleaseStore[pKey][indId] = {
      stance: mappedStance,
      note: item.note || "",
      manual: false,
      autoSource: "KALENDER",
      releasedAtWib: item.released_at_wib || "",
    };
    appliedCount += 1;
  }
  if (appliedCount > 0) savePrereleaseStore();
  return appliedCount;
}

async function loadAutoLeadingIndicators({ forceRefresh = false, overwriteManual = false, showToastFeedback = false } = {}) {
  try {
    const data = await apiFetchJson(`/api/leading-indicators/auto?force_refresh=${forceRefresh}`);
    state.autoLeadingData = data;
    const count = applyAutoLeadingIndicators(data.indicators || [], { overwriteManual });
    if (state.evalMode === "pillar") renderPrereleasePanel();
    if (showToastFeedback) {
      if (count > 0) {
        showToast(`Berhasil mengisi otomatis ${count} indikator pendukung dari kalender.`, "success", 2800);
      } else {
        showToast("Belum ada data indikator pendukung terbaru untuk diisi otomatis.", "info", 2800);
      }
    }
  } catch (err) {
    if (showToastFeedback) showToast(`Gagal memuat indikator otomatis: ${err.message}`, "error");
  }
}

function computePrereleaseSummary(pillarKey) {
  const pillar = findPillarSpec(pillarKey);
  if (!pillar) {
    return { code: "UNSET", label: "BELUM DIISI", tone: "slate", hawkish: 0, neutral: 0, dovish: 0 };
  }
  let hawkish = 0;
  let neutral = 0;
  let dovish = 0;
  for (const ind of pillar.leading_indicators) {
    const sel = getIndicatorSelection(pillarKey, ind);
    if (sel.stance === "hawkish") hawkish += 1;
    else if (sel.stance === "dovish") dovish += 1;
    else if (sel.stance === "neutral") neutral += 1;
  }
  const totalSet = hawkish + neutral + dovish;
  if (totalSet === 0) {
    return { code: "UNSET", label: "BELUM DIISI", tone: "slate", hawkish, neutral, dovish };
  }
  if (hawkish > dovish) {
    return {
      code: "HAWKISH",
      label: "CONDONG HAWKISH USD (BEARISH XAU)",
      tone: "red",
      hawkish,
      neutral,
      dovish,
    };
  }
  if (dovish > hawkish) {
    return {
      code: "DOVISH",
      label: "CONDONG DOVISH USD (BULLISH XAU)",
      tone: "green",
      hawkish,
      neutral,
      dovish,
    };
  }
  return { code: "MIXED", label: "CAMPURAN / NETRAL", tone: "amber", hawkish, neutral, dovish };
}

function renderPrereleasePanel() {
  const detailsEl = $("prerelease-details");
  if (state.evalMode !== "pillar") {
    detailsEl.hidden = true;
    return;
  }
  detailsEl.hidden = false;

  const pillar = findPillarSpec(state.activePillarKey);
  if (!pillar) return;

  $("prerelease-summary-title").textContent = `Tahap 1: Data Pendukung Pra-Rilis — ${pillar.title}`;

  const listEl = $("leading-indicators-list");
  listEl.innerHTML = pillar.leading_indicators
    .map((ind) => {
      const sel = getIndicatorSelection(pillar.key, ind);
      const extLinkHtml = ind.external_url
        ? `<a class="ext-link" href="${escapeHtml(ind.external_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(
            ind.external_label || "Buka Sumber"
          )} ↗</a>`
        : "";
      const autoBadgeHtml = sel.autoBadge
        ? `<span class="pill pill-pillar">${escapeHtml(sel.autoBadge)}</span>`
        : "";

      return `
        <div class="leading-row" data-li-key="${escapeHtml(ind.key)}">
          <div class="leading-meta">
            <div class="leading-title-line">
              <span class="leading-name">${escapeHtml(ind.name)}</span>
              ${extLinkHtml}
              ${autoBadgeHtml}
            </div>
            <p class="leading-desc">${escapeHtml(ind.description)}</p>
          </div>
          <div class="leading-controls">
            <div class="stance-pills" role="group" aria-label="Status ${escapeHtml(ind.name)}">
              <button type="button" class="stance-btn" data-stance="hawkish" aria-pressed="${
                sel.stance === "hawkish" ? "true" : "false"
              }">Panas (Hawkish)</button>
              <button type="button" class="stance-btn" data-stance="neutral" aria-pressed="${
                sel.stance === "neutral" ? "true" : "false"
              }">Netral</button>
              <button type="button" class="stance-btn" data-stance="dovish" aria-pressed="${
                sel.stance === "dovish" ? "true" : "false"
              }">Dingin (Dovish)</button>
            </div>
            <input type="text" class="leading-note-input" data-li-note="${escapeHtml(
              ind.key
            )}" placeholder="Catatan/angka singkat (opsional)..." value="${escapeHtml(sel.note)}">
          </div>
        </div>
      `;
    })
    .join("");

  listEl.querySelectorAll(".leading-row").forEach((row) => {
    const indKey = row.dataset.liKey;
    row.querySelectorAll(".stance-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const chosen = btn.dataset.stance;
        if (!state.prereleaseStore[pillar.key]) state.prereleaseStore[pillar.key] = {};
        const prev = state.prereleaseStore[pillar.key][indKey] || { stance: "", note: "" };
        const nextStance = prev.stance === chosen ? "" : chosen;
        const noteInput = row.querySelector(`[data-li-note="${indKey}"]`);
        state.prereleaseStore[pillar.key][indKey] = {
          stance: nextStance,
          note: noteInput ? noteInput.value : prev.note,
          manual: true,
        };
        savePrereleaseStore();
        renderPrereleasePanel();
      });
    });

    const noteInput = row.querySelector(`[data-li-note="${indKey}"]`);
    if (noteInput) {
      noteInput.addEventListener("change", () => {
        if (!state.prereleaseStore[pillar.key]) state.prereleaseStore[pillar.key] = {};
        const prev = state.prereleaseStore[pillar.key][indKey] || { stance: "", note: "" };
        state.prereleaseStore[pillar.key][indKey] = {
          stance: prev.stance,
          note: noteInput.value.trim(),
          manual: true,
        };
        savePrereleaseStore();
      });
    }
  });

  updatePrereleaseSummaryBar();
}

function updatePrereleaseSummaryBar() {
  const summary = computePrereleaseSummary(state.activePillarKey);
  const pill = $("prerelease-summary-pill");
  const inlineBias = $("prerelease-summary-inline");
  const openHint = $("prerelease-open-hint");
  const detailsEl = $("prerelease-details");
  const text = $("prerelease-bias-text");
  const tally = $("prerelease-tally");

  const shortBias =
    summary.code === "HAWKISH"
      ? "HAWKISH USD"
      : summary.code === "DOVISH"
      ? "DOVISH USD"
      : summary.code === "MIXED"
      ? "CAMPURAN"
      : "BELUM DIISI";

  pill.textContent = shortBias;
  pill.className = `pill pill-${summary.tone === "red" ? "red" : summary.tone === "green" ? "green" : summary.tone === "amber" ? "amber" : "slate"}`;
  if (inlineBias) inlineBias.textContent = `Bias: ${shortBias}`;
  if (openHint && detailsEl) openHint.textContent = detailsEl.open ? "[Tutup]" : "[Buka/Isi]";

  text.textContent = summary.label;
  text.className = `bias-value tone-${summary.tone}`;
  tally.textContent = `${summary.hawkish} Panas • ${summary.neutral} Netral • ${summary.dovish} Dingin`;
}

// ============================================================================
// Rendering 4 Pilar (1-Row Pill Strip), Mode Switch & Form Input Komponen
// ============================================================================
function renderPillarCards() {
  const container = $("pillar-cards");
  const pillars = state.pillarsMeta?.pillars || [];

  container.innerHTML = pillars
    .map((p) => {
      const isActive = p.key === state.activePillarKey;
      const tint = PILLAR_TINTS[p.key] || "rgba(56, 189, 248, 0.12)";
      return `
        <button type="button" class="pillar-pill-tab" data-pillar-key="${escapeHtml(p.key)}" aria-pressed="${
          isActive ? "true" : "false"
        }" title="${escapeHtml(p.subtitle)}" style="--card-accent:${escapeHtml(p.accent_color)};--card-tint:${tint};">
          <span class="pillar-pill-icon">${PILLAR_ICONS[p.key] || ""}</span>
          <span>${escapeHtml(p.short_title || p.title)}</span>
        </button>
      `;
    })
    .join("");

  container.querySelectorAll(".pillar-pill-tab").forEach((card) => {
    card.addEventListener("click", () => {
      state.userPickedBundle = true;
      state.manualDirty = false;
      selectPillar(card.dataset.pillarKey);
      if (state.autoWatchEnabled) {
        syncLiveWatch({ autoSelect: false, forceRefresh: false });
      }
    });
  });
}

function renderPillarBundlePills() {
  const pillar = findPillarSpec(state.activePillarKey);
  const container = $("pillar-bundle-pills");
  if (!pillar) return;

  if (!pillar.bundle_keys.includes(state.activeBundleKey)) {
    state.activeBundleKey = pillar.bundle_keys[0];
  }

  container.innerHTML = pillar.bundles
    .map(
      (b) => `
      <button type="button" class="bundle-pill-btn" data-bundle-key="${escapeHtml(b.key)}" aria-pressed="${
        b.key === state.activeBundleKey ? "true" : "false"
      }">${escapeHtml(b.display_name)}</button>
    `
    )
    .join("");

  container.querySelectorAll(".bundle-pill-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.userPickedBundle = true;
      state.manualDirty = false;
      state.activeBundleKey = btn.dataset.bundleKey;
      renderPillarBundlePills();
      const prefill = getLivePrefillForBundle(state.activeBundleKey);
      renderCalculatorInputs(prefill);
      if ($("tahap2-live-badge")) $("tahap2-live-badge").hidden = !prefill;
      scheduleThresholdUpdate(true);
      if (state.autoWatchEnabled) {
        syncLiveWatch({ autoSelect: false, forceRefresh: false });
      }
    });
  });
}

function selectPillar(pillarKey, { bundleKey = null, prefillMap = null } = {}) {
  const pillar = findPillarSpec(pillarKey);
  if (!pillar) return;
  state.activePillarKey = pillar.key;
  state.activeBundleKey =
    bundleKey && pillar.bundle_keys.includes(bundleKey) ? bundleKey : pillar.bundle_keys[0];
  $("workstation-root").dataset.pillar = pillar.key;

  const effectivePrefill = prefillMap !== null ? prefillMap : getLivePrefillForBundle(state.activeBundleKey);
  renderPillarCards();
  renderPillarBundlePills();
  renderPrereleasePanel();
  renderCalculatorInputs(effectivePrefill);
  if ($("tahap2-live-badge")) $("tahap2-live-badge").hidden = !effectivePrefill;
  scheduleThresholdUpdate(true);
}

function getLivePrefillForBundle(bundleKey) {
  const liveCompMap = state.liveWatchData?.prefilled_components?.[bundleKey]
    || state.liveWatchData?.numeric_target?.prefilled_components?.[bundleKey];
  if (!liveCompMap) return null;
  const out = {};
  for (const [indKey, entry] of Object.entries(liveCompMap)) {
    out[indKey] = {
      actual: entry.actual ?? "",
      forecast: entry.forecast ?? "",
      old_previous: entry.old_previous ?? "",
      revised_previous: entry.revised_previous ?? entry.old_previous ?? "",
    };
  }
  return Object.keys(out).length ? out : null;
}

function setEvalMode(mode, { prefillMap = null } = {}) {
  state.evalMode = mode;
  document.querySelectorAll(".seg-btn").forEach((btn) => {
    btn.setAttribute("aria-pressed", btn.dataset.mode === mode ? "true" : "false");
  });

  $("pillar-selector-wrap").hidden = mode !== "pillar";
  $("pillar-bundles-bar").hidden = mode !== "pillar";
  $("simultaneous-selector-wrap").hidden = mode !== "simultaneous";
  $("single-selector-wrap").hidden = mode !== "single";

  const captions = {
    pillar: "",
    simultaneous: "Evaluasi 2 paket bersamaan untuk deteksi konflik lintas-paket.",
    single: "Hitung 1 indikator ekonomi AS pilihan Anda pada bobot 100%.",
  };
  $("workstation-mode-caption").textContent = captions[mode] || "";

  let effectivePrefill = prefillMap;
  if (!effectivePrefill && mode === "pillar" && !state.manualDirty) {
    effectivePrefill = getLivePrefillForBundle(state.activeBundleKey);
  }

  renderPrereleasePanel();
  renderCalculatorInputs(effectivePrefill);
  scheduleThresholdUpdate(true);
}

function getActiveBundleSpecsForForm() {
  if (state.evalMode === "single") {
    const indKey = $("select-single-indicator").value;
    const ind = findIndicatorSpec(indKey);
    if (!ind) return [];
    return [
      {
        key: `SINGLE_RELEASE:${ind.key}`,
        display_name: `${ind.display_name} (Rilis Tunggal)`,
        primary_revision_indicator: ind.key,
        revision_weight: "0.15",
        components: [
          {
            indicator_key: ind.key,
            display_name: ind.display_name,
            unit: ind.unit,
            historical_std_dev: ind.historical_std_dev,
            polarity: ind.polarity,
            weight_pct: 100,
            is_revision_indicator: true,
            placeholder: ind.placeholder,
          },
        ],
      },
    ];
  }

  if (state.evalMode === "simultaneous") {
    const b1 = findBundleSpec($("select-bundle-1").value);
    const b2 = findBundleSpec($("select-bundle-2").value);
    return [b1, b2].filter(Boolean);
  }

  const active = findBundleSpec(state.activeBundleKey);
  return active ? [active] : [];
}

function unitPlaceholder(unit) {
  if (unit === "PERCENT") return "mis. 0,3%";
  if (unit === "THOUSANDS") return "mis. 250K";
  return "mis. 52.4";
}

function renderCalculatorInputs(prefillMap = null) {
  const specs = getActiveBundleSpecsForForm();
  const container = $("bundle-inputs-container");

  container.innerHTML = specs
    .map((bundle, slotIdx) => {
      const revInfo = bundle.revision_hard_conflict_z
        ? `Revisi Sensitif: ${bundle.revision_weight}x (blokir >= ±${bundle.revision_hard_conflict_z}σ)`
        : `Revisi Standar: ${bundle.revision_weight}x`;

      const rowsHtml = bundle.components
        .map((comp) => {
          const pf = prefillMap?.[comp.indicator_key] || {};
          const ph = comp.placeholder || unitPlaceholder(comp.unit);
          const polLabel = comp.polarity > 0 ? "+ USD Kuat" : "- USD Lemah";
          const revClass = comp.is_revision_indicator ? "rev-highlight" : "";
          const revTag = comp.is_revision_indicator
            ? ` <span class="pill pill-pillar">Jangkar</span>`
            : "";

          return `
            <div class="comp-input-row" data-slot="${slotIdx}" data-bundle="${escapeHtml(bundle.key)}" data-indicator="${escapeHtml(comp.indicator_key)}">
              <div class="comp-meta-col">
                <div class="comp-meta-name">${escapeHtml(comp.display_name)}${revTag}</div>
                <div class="comp-meta-sub">Bobot ${comp.weight_pct}% &bull; σ=${escapeHtml(comp.historical_std_dev)} &bull; ${polLabel}</div>
              </div>
              <div>
                <label class="mini-label" for="in-${slotIdx}-${comp.indicator_key}-actual">Aktual</label>
                <input id="in-${slotIdx}-${comp.indicator_key}-actual" data-field="actual" type="text" class="input-control input-sm mono" placeholder="${ph}" value="${escapeHtml(pf.actual ?? "")}" autocomplete="off">
              </div>
              <div>
                <label class="mini-label" for="in-${slotIdx}-${comp.indicator_key}-forecast">Forecast</label>
                <input id="in-${slotIdx}-${comp.indicator_key}-forecast" data-field="forecast" type="text" class="input-control input-sm mono" placeholder="${ph}" value="${escapeHtml(pf.forecast ?? "")}" autocomplete="off">
              </div>
              <div class="${revClass}">
                <label class="mini-label" for="in-${slotIdx}-${comp.indicator_key}-old">Prev Lama</label>
                <input id="in-${slotIdx}-${comp.indicator_key}-old" data-field="old_previous" type="text" class="input-control input-sm mono" placeholder="Opsional" value="${escapeHtml(pf.old_previous ?? "")}" autocomplete="off">
              </div>
              <div class="${revClass}">
                <label class="mini-label" for="in-${slotIdx}-${comp.indicator_key}-rev">Revisi Prev</label>
                <input id="in-${slotIdx}-${comp.indicator_key}-rev" data-field="revised_previous" type="text" class="input-control input-sm mono" placeholder="= Prev Lama" value="${escapeHtml(pf.revised_previous ?? "")}" autocomplete="off">
              </div>
            </div>
          `;
        })
        .join("");

      return `
        <div class="bundle-box" data-slot-box="${slotIdx}" data-bundle-key="${escapeHtml(bundle.key)}">
          <div class="bundle-box-head">
            <h3 class="bundle-box-title">${specs.length > 1 ? `Paket ${slotIdx + 1}: ` : ""}${escapeHtml(bundle.display_name)}</h3>
            <span class="pill pill-slate">${escapeHtml(revInfo)}</span>
          </div>
          ${rowsHtml}
        </div>
      `;
    })
    .join("");

  // Perbarui Peta Ambang Pra-Rilis & tandai edit manual agar polling tidak menimpa
  container.querySelectorAll("input").forEach((input) => {
    input.addEventListener("input", () => {
      state.manualDirty = true;
      if ($("tahap2-live-badge")) $("tahap2-live-badge").hidden = true;
      if (input.dataset.field === "forecast") scheduleThresholdUpdate(false);
    });
  });
}

function renderRegimeChips() {
  const container = $("regime-chips");
  if (!container || !state.metadata?.regimes) return;
  container.innerHTML = state.metadata.regimes
    .map((r) => {
      const shortLabel = REGIME_SHORT_LABELS[r.key] || r.label_id;
      const isActive = r.key === state.activeRegimeKey;
      return `
        <button type="button" class="regime-chip" data-regime="${escapeHtml(r.key)}" aria-pressed="${
          isActive ? "true" : "false"
        }" title="${escapeHtml(r.label_id)} — SELL >= +${escapeHtml(r.bearish_threshold)} | BUY <= -${escapeHtml(r.bullish_threshold)}">${escapeHtml(shortLabel)}</button>
      `;
    })
    .join("");

  container.querySelectorAll(".regime-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.userPickedRegime = true;
      setActiveRegime(chip.dataset.regime);
    });
  });
}

function setActiveRegime(regimeKey) {
  if (!regimeKey) return;
  state.activeRegimeKey = regimeKey;
  document.querySelectorAll(".regime-chip").forEach((chip) => {
    chip.setAttribute("aria-pressed", chip.dataset.regime === regimeKey ? "true" : "false");
  });
  updateRegimeHintAndGuardrail();
}

function updateRegimeHintAndGuardrail() {
  const regimeKey = state.activeRegimeKey || "NORMAL";
  const regimeSpec = findRegimeSpec(regimeKey);
  $("regime-note-preview").textContent = regimeSpec ? regimeSpec.note : "";
  $("threshold-regime-chip").textContent = REGIME_SHORT_LABELS[regimeKey] || regimeKey;
  const cutoffEl = $("regime-cutoff-readout");
  if (cutoffEl && regimeSpec) {
    cutoffEl.textContent = `SELL >= +${regimeSpec.bearish_threshold} | BUY <= -${regimeSpec.bullish_threshold}`;
  }

  const rawMult = $("input-multiplier").value.trim().replace(",", ".");
  const parsedNum = Number(rawMult);
  const isOverOne = !Number.isNaN(parsedNum) && parsedNum > 1.0;
  const isDefensive = Boolean(regimeSpec?.is_defensive);

  const warnEl = $("multiplier-guardrail-msg");
  const forceWrap = $("wrap-force-multiplier");
  if (isDefensive && isOverOne) {
    warnEl.textContent =
      "Guardrail Defensif: Pengali > 1.00x otomatis dibatasi ke 1.00x kecuali opsi Paksa dicentang.";
    warnEl.hidden = false;
    forceWrap.hidden = false;
  } else {
    warnEl.hidden = true;
    forceWrap.hidden = true;
    $("chk-force-multiplier").checked = false;
  }
  scheduleThresholdUpdate(false);
}

// ============================================================================
// Live Peta Ambang Pra-Rilis (POST /api/thresholds — Exact Decimal)
// ============================================================================
function scheduleThresholdUpdate(immediate = false) {
  if (state.thresholdTimer) {
    window.clearTimeout(state.thresholdTimer);
    state.thresholdTimer = null;
  }
  if (immediate) {
    refreshThresholdMaps();
  } else {
    state.thresholdTimer = window.setTimeout(refreshThresholdMaps, 160);
  }
}

function renderThresholdMapsArray(validMaps) {
  const emptyEl = $("threshold-empty");
  const listEl = $("threshold-list");
  if (!Array.isArray(validMaps) || !validMaps.length) {
    emptyEl.hidden = false;
    listEl.hidden = true;
    listEl.innerHTML = "";
    return;
  }

  emptyEl.hidden = true;
  listEl.hidden = false;
  listEl.innerHTML = validMaps
    .map((tm) => {
      const warns = (tm.warnings || [])
        .map((w) => `<div class="inline-alert">! ${escapeHtml(w)}</div>`)
        .join("");
      const foot = tm.footnote
        ? `<p class="threshold-footnote">${escapeHtml(tm.footnote)}</p>`
        : "";
      const polHint =
        tm.anchor_polarity < 0
          ? "Polaritas Terbalik (Angka naik = Bullish XAU)"
          : "Polaritas Searah USD (Angka naik = Bearish XAU)";

      return `
        <div class="threshold-item">
          <div class="threshold-item-head">
            <span class="threshold-anchor-name">${escapeHtml(tm.anchor_display_name)}</span>
            <span class="threshold-fcst-tag mono">Fcst ${escapeHtml(tm.anchor_forecast_display)} &bull; M=${escapeHtml(tm.effective_multiplier)}x</span>
          </div>
          <div class="trigger-bar" aria-label="Peta Ambang Pemicu ${escapeHtml(tm.anchor_display_name)}">
            <div class="trigger-zone zone-buy">
              <span class="zone-title">BUY XAUUSD</span>
              <span class="zone-value">${escapeHtml(tm.buy_label)}</span>
              <span class="zone-sub">${escapeHtml(tm.strong_buy_label)}</span>
            </div>
            <div class="trigger-zone zone-neutral">
              <span class="zone-title">ZONA NETRAL / SKIP</span>
              <span class="zone-value">${escapeHtml(tm.neutral_range_label)}</span>
              <span class="zone-sub">Ambang -${escapeHtml(tm.bullish_threshold)} / +${escapeHtml(tm.bearish_threshold)}</span>
            </div>
            <div class="trigger-zone zone-sell">
              <span class="zone-title">SELL XAUUSD</span>
              <span class="zone-value">${escapeHtml(tm.sell_label)}</span>
              <span class="zone-sub">${escapeHtml(tm.strong_sell_label)}</span>
            </div>
          </div>
          <div class="comp-meta-sub" style="margin-top:0.45rem;">${escapeHtml(polHint)}</div>
          ${warns ? `<div class="inline-alerts">${warns}</div>` : ""}
          ${foot}
        </div>
      `;
    })
    .join("");
}

// ============================================================================
// Mode Auto-Pantau Live, Countdown, Web Audio Chime & Fokus Output (v2.3.0)
// ============================================================================
function loadLivePrefs() {
  try {
    const rawWatch = window.localStorage.getItem(AUTO_WATCH_STORAGE_KEY);
    state.autoWatchEnabled = rawWatch === null ? true : rawWatch === "true";
    state.focusOutputEnabled = window.localStorage.getItem(FOCUS_OUTPUT_STORAGE_KEY) === "true";
    const rawSound = window.localStorage.getItem(SOUND_ENABLED_STORAGE_KEY);
    state.soundEnabled = rawSound === null ? true : rawSound === "true";
    const rawHandled = window.localStorage.getItem(LIVE_HANDLED_KEYS_STORAGE_KEY);
    const parsedHandled = rawHandled ? JSON.parse(rawHandled) : [];
    state.liveHandledKeys = new Set(Array.isArray(parsedHandled) ? parsedHandled.slice(-100) : []);
  } catch {
    state.autoWatchEnabled = true;
    state.focusOutputEnabled = false;
    state.soundEnabled = true;
    state.liveHandledKeys = new Set();
  }
  $("chk-auto-watch").checked = state.autoWatchEnabled;
  $("chk-focus-output").checked = state.focusOutputEnabled;
  applyFocusOutputMode(state.focusOutputEnabled);
  syncSoundButtonUi();
}

function saveLiveHandledKey(key) {
  state.liveHandledKeys.add(key);
  try {
    window.localStorage.setItem(
      LIVE_HANDLED_KEYS_STORAGE_KEY,
      JSON.stringify(Array.from(state.liveHandledKeys).slice(-100))
    );
  } catch {
    // Abaikan kuota penuh
  }
}

function applyFocusOutputMode(enabled) {
  $("workstation-root").classList.toggle("focus-output", Boolean(enabled));
  const t1 = $("prerelease-details");
  const t2 = $("tahap2-details");
  if (enabled) {
    if (t1) t1.open = false;
    if (t2) t2.open = false;
  } else {
    // Tahap 1 tetap ringkas (collapsed) secara default agar layar tetap rapi
    if (t2) t2.open = true;
  }
  updatePrereleaseSummaryBar();
}

function syncSoundButtonUi() {
  const btn = $("btn-toggle-sound");
  if (!btn) return;
  btn.setAttribute("aria-pressed", String(state.soundEnabled));
  $("sound-icon").textContent = state.soundEnabled ? "🔔" : "🔇";
  $("sound-label").textContent = state.soundEnabled ? "Suara" : "Mute";
}

function playReadyChime() {
  if (!state.soundEnabled) return;
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  if (!AudioCtx) return;
  try {
    const ctx = new AudioCtx();
    const notes = [659.25, 880.0]; // E5 -> A5 chime lembut
    notes.forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = freq;
      const startAt = ctx.currentTime + idx * 0.14;
      gain.gain.setValueAtTime(0.001, startAt);
      gain.gain.exponentialRampToValueAtTime(0.11, startAt + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, startAt + 0.28);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(startAt);
      osc.stop(startAt + 0.3);
    });
  } catch {
    // Abaikan blokir autoplay audio browser
  }
}

function formatCountdownMs(diffMs) {
  const totalSec = Math.floor(Math.abs(diffMs) / 1000);
  const h = Math.floor(totalSec / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  const pad = (n) => String(n).padStart(2, "0");
  const core = `${pad(h)}j ${pad(m)}m ${pad(s)}d`;
  return diffMs >= 0 ? core : `T+${core}`;
}

function startLiveCountdownTicker() {
  if (state.liveCountdownTimer) window.clearInterval(state.liveCountdownTimer);
  const tick = () => {
    const el = $("live-countdown");
    if (el) {
      el.textContent = state.liveTargetReleaseMs
        ? formatCountdownMs(state.liveTargetReleaseMs - Date.now())
        : "--j --m --d";
    }
    const qMeta = $("qual-alert-meta");
    if (qMeta && state.qualAlertReleaseMs && state.qualAlertMetaBase) {
      qMeta.textContent = `${state.qualAlertMetaBase} • ${formatCountdownMs(
        state.qualAlertReleaseMs - Date.now()
      )}`;
    }
  };
  tick();
  state.liveCountdownTimer = window.setInterval(tick, 1000);
}

function renderQualitativeAlertStrip(alertObj) {
  const strip = $("qualitative-alert-strip");
  if (!strip) return;
  if (!alertObj) {
    strip.hidden = true;
    state.qualAlertReleaseMs = null;
    state.qualAlertMetaBase = "";
    return;
  }

  strip.hidden = false;
  $("qual-alert-title").textContent = alertObj.title;
  const wibShort = normalizeColonTime(String(alertObj.timestamp_wib || "").replace(":00 WIB", " WIB"));
  const ms = Date.parse(alertObj.timestamp_utc);
  state.qualAlertReleaseMs = Number.isNaN(ms) ? null : ms;
  state.qualAlertMetaBase = wibShort;
  $("qual-alert-meta").textContent = state.qualAlertReleaseMs
    ? `${wibShort} • ${formatCountdownMs(state.qualAlertReleaseMs - Date.now())}`
    : wibShort;

  $("qual-guide-hawkish").textContent = alertObj.hawkish_summary || "";
  $("qual-guide-dovish").textContent = alertObj.dovish_summary || "";
  $("qual-guide-protocol").textContent = alertObj.protocol || "";
}

function updateLiveCommandBar(data) {
  const bar = $("live-command-bar");
  const badge = $("live-status-badge");
  const statusText = $("live-status-text");
  const titleEl = $("live-target-title");
  const timeEl = $("live-target-time");
  const concTag = $("live-concurrent-tag");
  const syncMeta = $("live-sync-meta");

  const activeTarget = data?.numeric_target || data?.target_event || null;
  const ws = state.autoWatchEnabled ? activeTarget?.watch_state || data?.watch_state || "WAITING" : "PAUSED";
  bar.dataset.state = ws;

  const badgeMap = {
    WAITING: ["state-waiting", "MENUNGGU RILIS"],
    ARMED: ["state-armed", "ARMED"],
    POLLING_ACTUAL: ["state-polling", "MEMANTAU LIVE..."],
    ACTUAL_READY: ["state-ready", "OUTPUT SIAP"],
    QUALITATIVE_ONLY: ["state-qualitative", "KUALITATIF"],
    PAUSED: ["state-paused", "NONAKTIF"],
  };
  const [cls, lbl] = badgeMap[ws] || badgeMap.WAITING;
  badge.className = `live-badge ${cls}`;
  statusText.textContent = lbl;

  if (activeTarget) {
    titleEl.textContent = activeTarget.title;
    const wibDisp = normalizeColonTime(activeTarget.timestamp_wib);
    const etDisp = normalizeColonTime(activeTarget.timestamp_et);
    timeEl.textContent = `${wibDisp} (${etDisp})`;
    concTag.hidden = !activeTarget.is_concurrent;
    const ms = Date.parse(activeTarget.timestamp_utc);
    state.liveTargetReleaseMs = Number.isNaN(ms) ? null : ms;
  } else {
    titleEl.textContent = "Tidak ada rilis USD Tier-1 minggu ini.";
    timeEl.textContent = "";
    concTag.hidden = true;
    state.liveTargetReleaseMs = null;
  }

  const cacheTxt = data?.from_cache ? (data.is_stale_cache ? "Cache Lama" : "Cache") : "Live";
  syncMeta.textContent = data?.last_synced_wib
    ? `• ${normalizeColonTime(data.last_synced_wib)} (${cacheTxt})`
    : "";
}

function renderQualitativeGuidancePanel(data) {
  const g = data?.qualitative_guidance;
  if (!g || !data?.target_event) return;
  $("result-empty").hidden = true;
  $("result-content").hidden = false;
  $("cross-bundle-panel").hidden = true;
  $("scored-results-list").innerHTML = `
    <div class="qualitative-card">
      <h3>${escapeHtml(data.target_event.title)} — Event-Risk Kualitatif</h3>
      <p><strong>Hawkish USD (Bearish XAUUSD):</strong> ${escapeHtml(g.hawkish)}</p>
      <p><strong>Dovish USD (Bullish XAUUSD):</strong> ${escapeHtml(g.dovish)}</p>
      <p class="conflict-guidance-note">${escapeHtml(g.protocol)}</p>
    </div>
  `;
  renderInteractiveChecklist(state.metadata?.checklist || []);
  $("btn-save-journal").disabled = true;
  $("btn-save-journal").textContent = "Event Kualitatif (Tanpa Z-Score)";
}

function clearLivePollTimer() {
  if (state.livePollTimer) {
    window.clearTimeout(state.livePollTimer);
    state.livePollTimer = null;
  }
}

function scheduleNextLivePoll(data) {
  clearLivePollTimer();
  if (!state.autoWatchEnabled) return;
  const activeTarget = data?.numeric_target || data?.target_event;
  if (!activeTarget) return;

  const deltaSec = Number(activeTarget.seconds_until_release ?? 9999);
  const ws = activeTarget.watch_state || data.watch_state;

  // Jangan terus polling cepat bila data aktual sudah siap & ditangani
  if (ws === "ACTUAL_READY" || ws === "QUALITATIVE_ONLY") return;

  // > 30 menit sebelum rilis: pasang 1 timer bangun otomatis tepat di T-30m (maks 6 jam)
  if (deltaSec > 1800) {
    const wakeMs = Math.min(Math.max((deltaSec - 1795) * 1000, 60000), 6 * 60 * 60 * 1000);
    state.livePollTimer = window.setTimeout(() => {
      syncLiveWatch({ autoSelect: !state.userPickedBundle, forceRefresh: false });
    }, wakeMs);
    return;
  }

  // -20m s/d +1m (POLLING_ACTUAL): tiap 12 detik force_refresh=true (dilindungi guard server 10s)
  if (ws === "POLLING_ACTUAL" || (deltaSec >= -1200 && deltaSec <= 60)) {
    state.livePollTimer = window.setTimeout(() => {
      syncLiveWatch({ autoSelect: !state.userPickedBundle, forceRefresh: true });
    }, 12000);
    return;
  }

  // 1m..30m (ARMED): tiap 60 detik untuk menangkap perubahan Forecast menit akhir
  if (deltaSec > 60 && deltaSec <= 1800) {
    state.livePollTimer = window.setTimeout(() => {
      syncLiveWatch({ autoSelect: !state.userPickedBundle, forceRefresh: false });
    }, 60000);
  }
}

async function syncLiveWatch({ autoSelect = false, forceRefresh = false, manualTrigger = false } = {}) {
  const btn = $("btn-sync-live-now");
  if (manualTrigger && btn) {
    btn.disabled = true;
    btn.textContent = "Sinkron...";
  }

  try {
    const params = new URLSearchParams();
    if (!autoSelect && state.evalMode === "pillar" && state.activeBundleKey) {
      params.set("bundle_key", state.activeBundleKey);
    }
    if (state.userPickedRegime && state.activeRegimeKey) {
      params.set("regime", state.activeRegimeKey);
    } else if (!autoSelect && state.activeRegimeKey) {
      params.set("regime", state.activeRegimeKey);
    }
    params.set("multiplier", $("input-multiplier")?.value.trim() || "1.00");
    params.set("force_refresh", String(Boolean(forceRefresh)));
    if (state.evalMode === "pillar") {
      params.set("pre_release_bias", computePrereleaseSummary(state.activePillarKey).code);
    }

    const data = await apiFetchJson(`/api/live-watch?${params.toString()}`);
    state.liveWatchData = data;
    updateThinLiquidityBanner(
      data.thin_liquidity_detected,
      data.thin_liquidity_alert,
      data.detected_holidays
    );
    if (!state.userPickedRegime && data.recommended_regime && data.recommended_regime !== state.activeRegimeKey) {
      setActiveRegime(data.recommended_regime);
    }
    renderQualitativeAlertStrip(data.qualitative_alert);
    updateLiveCommandBar(data);

    const tgt = data.numeric_target || data.target_event;
    if (!tgt) {
      if (manualTrigger) showToast("Belum ada jadwal USD Tier-1 minggu ini.", "info");
      return;
    }

    const prefillSource = tgt.prefilled_components || data.prefilled_components || {};
    const thresholdSource = tgt.thresholds || data.thresholds || {};
    const autoSignalSource = tgt.auto_signal || data.auto_signal || null;
    const bundleKeysReturned = tgt.bundle_keys || [];
    const matchesDisplayedBundle =
      autoSelect ||
      manualTrigger ||
      (state.evalMode === "pillar" && bundleKeysReturned.includes(state.activeBundleKey));

    // Auto-select Pilar & Paket target numerik saat load awal (atau tombol Sinkronkan)
    if (
      tgt.category === "NUMERIC_BUNDLE" &&
      (autoSelect || manualTrigger) &&
      (!state.manualDirty || manualTrigger)
    ) {
      const mergedPrefill = {};
      for (const bk of bundleKeysReturned) {
        const compMap = prefillSource[bk] || {};
        for (const [indKey, entry] of Object.entries(compMap)) {
          mergedPrefill[indKey] = {
            actual: entry.actual ?? "",
            forecast: entry.forecast ?? "",
            old_previous: entry.old_previous ?? "",
            revised_previous: entry.revised_previous ?? entry.old_previous ?? "",
          };
        }
      }

      if (bundleKeysReturned.length >= 2) {
        $("select-bundle-1").value = bundleKeysReturned[0];
        $("select-bundle-2").value = bundleKeysReturned[1];
        setEvalMode("simultaneous", { prefillMap: mergedPrefill });
      } else if (bundleKeysReturned.length === 1) {
        const targetPillar =
          tgt.pillar_key || getPillarForBundle(bundleKeysReturned[0]) || state.activePillarKey;
        state.evalMode = "pillar";
        document.querySelectorAll(".seg-btn").forEach((sBtn) => {
          sBtn.setAttribute("aria-pressed", sBtn.dataset.mode === "pillar" ? "true" : "false");
        });
        $("pillar-selector-wrap").hidden = false;
        $("pillar-bundles-bar").hidden = false;
        $("simultaneous-selector-wrap").hidden = true;
        $("single-selector-wrap").hidden = true;
        selectPillar(targetPillar, { bundleKey: bundleKeysReturned[0], prefillMap: mergedPrefill });
      }

      state.manualDirty = false;
      const liveBadge = $("tahap2-live-badge");
      if (liveBadge) liveBadge.hidden = false;
    } else if (
      tgt.category === "NUMERIC_BUNDLE" &&
      matchesDisplayedBundle &&
      !state.manualDirty
    ) {
      for (const bk of bundleKeysReturned) {
        const compMap = prefillSource[bk] || {};
        for (const [indKey, entry] of Object.entries(compMap)) {
          const row = document.querySelector(`.comp-input-row[data-indicator="${indKey}"]`);
          if (!row) continue;
          const setIf = (field, val) => {
            const inp = row.querySelector(`[data-field="${field}"]`);
            if (inp && val !== null && val !== undefined) inp.value = String(val);
          };
          setIf("actual", entry.actual);
          setIf("forecast", entry.forecast);
          setIf("old_previous", entry.old_previous);
          setIf("revised_previous", entry.revised_previous);
        }
      }
      const liveBadge = $("tahap2-live-badge");
      if (liveBadge) liveBadge.hidden = false;
    }

    // Tampilkan Peta Ambang HANYA jika target cocok dengan paket yang sedang dibuka di kalkulator
    const tMaps = Object.values(thresholdSource);
    if (matchesDisplayedBundle && tMaps.length > 0 && !state.manualDirty) {
      state.thresholdReqSeq += 1;
      renderThresholdMapsArray(tMaps);
    }

    // Penanganan state QUALITATIVE_ONLY & ACTUAL_READY
    if (data.watch_state === "QUALITATIVE_ONLY" && !data.numeric_target) {
      renderQualitativeGuidancePanel(data);
    } else if (data.watch_state === "ACTUAL_READY" && autoSignalSource && matchesDisplayedBundle) {
      state.lastScorePayload = {
        ...(tgt.bundle_keys?.length >= 2
          ? {
              bundles: tgt.bundle_keys.map((bk) => ({
                bundle_key: bk,
                readings: Object.fromEntries(
                  Object.entries(prefillSource[bk] || {}).map(([ik, ev]) => [
                    ik,
                    {
                      actual: ev.actual,
                      forecast: ev.forecast,
                      old_previous: ev.old_previous,
                      revised_previous: ev.revised_previous,
                    },
                  ])
                ),
              })),
            }
          : {
              bundle_key: tgt.primary_bundle_key,
              readings: Object.fromEntries(
                Object.entries(prefillSource[tgt.primary_bundle_key] || {}).map(([ik, ev]) => [
                  ik,
                  {
                    actual: ev.actual,
                    forecast: ev.forecast,
                    old_previous: ev.old_previous,
                    revised_previous: ev.revised_previous,
                  },
                ])
              ),
            }),
        market_regime: data.recommended_regime,
        macro_multiplier: data.effective_multiplier,
        dry_run: $("chk-dry-run").checked,
        pre_release_bias:
          state.evalMode === "pillar" ? computePrereleaseSummary(state.activePillarKey).code : "UNSET",
      };
      state.lastScoreResponse = {
        ...autoSignalSource,
        dry_run: $("chk-dry-run").checked,
      };
      renderScoringOutput(state.lastScoreResponse);

      if (!state.liveHandledKeys.has(tgt.event_id)) {
        saveLiveHandledKey(tgt.event_id);
        playReadyChime();
        showToast(`Data Aktual rilis! Output sinyal ${tgt.title} dihitung otomatis.`, "success", 5000);
        if (state.autoTelegramPref && !$("chk-dry-run").checked) {
          requestTelegramSend("score");
        }
      }
    }

    if (manualTrigger) {
      showToast(`Sinkronisasi live selesai (${data.watch_state}).`, "info", 2400);
    }

    scheduleNextLivePoll(data);
  } catch (err) {
    if (manualTrigger) showToast(`Gagal sinkronisasi live: ${err.message}`, "error");
  } finally {
    if (manualTrigger && btn) {
      btn.disabled = false;
      btn.textContent = "Sinkronkan";
    }
  }
}

async function refreshThresholdMaps() {
  const boxes = Array.from(document.querySelectorAll("[data-slot-box]"));
  const requests = [];

  for (const box of boxes) {
    const bundleKey = box.dataset.bundleKey;
    const forecasts = {};
    let hasAnyForecast = false;
    for (const row of box.querySelectorAll(".comp-input-row")) {
      const indKey = row.dataset.indicator;
      const val = row.querySelector('[data-field="forecast"]')?.value.trim() || "";
      forecasts[indKey] = val === "" ? null : val;
      if (val !== "") hasAnyForecast = true;
    }
    if (hasAnyForecast) {
      requests.push({
        bundle_key: bundleKey,
        forecasts,
        market_regime: state.activeRegimeKey,
        macro_multiplier: $("input-multiplier").value.trim() || "1.0",
        force_multiplier: $("chk-force-multiplier").checked,
      });
    }
  }

  if (!requests.length) {
    renderThresholdMapsArray([]);
    return;
  }

  const reqSeq = ++state.thresholdReqSeq;
  const settled = await Promise.allSettled(
    requests.map((body) =>
      apiFetchJson("/api/thresholds", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      })
    )
  );

  if (reqSeq !== state.thresholdReqSeq) return; // Abaikan respons usang

  const validMaps = settled
    .filter((r) => r.status === "fulfilled")
    .map((r) => r.value);

  renderThresholdMapsArray(validMaps);
}

// ============================================================================
// Evaluasi Skor (T+0) & Confluence vs. Maximum Surprise
// ============================================================================
function collectScorePayload({ allowImplausible = false } = {}) {
  const boxes = Array.from(document.querySelectorAll("[data-slot-box]"));
  const bundlesPayload = boxes.map((box) => {
    const bundleKey = box.dataset.bundleKey;
    const readings = {};
    for (const row of box.querySelectorAll(".comp-input-row")) {
      const indKey = row.dataset.indicator;
      const getVal = (field) => {
        const val = row.querySelector(`[data-field="${field}"]`)?.value.trim() || "";
        return val === "" ? null : val;
      };
      readings[indKey] = {
        actual: getVal("actual"),
        forecast: getVal("forecast"),
        old_previous: getVal("old_previous"),
        revised_previous: getVal("revised_previous"),
      };
    }
    return { bundle_key: bundleKey, readings };
  });

  if (state.evalMode === "simultaneous" && bundlesPayload.length === 2) {
    if (bundlesPayload[0].bundle_key === bundlesPayload[1].bundle_key) {
      throw new Error("Pilih dua paket berita yang berbeda untuk mode Serentak [2 Paket].");
    }
  }

  const preBias =
    state.evalMode === "pillar" ? computePrereleaseSummary(state.activePillarKey).code : "UNSET";

  const base = {
    market_regime: state.activeRegimeKey,
    macro_multiplier: $("input-multiplier").value.trim() || "1.0",
    force_multiplier: $("chk-force-multiplier").checked,
    dry_run: $("chk-dry-run").checked,
    allow_implausible: allowImplausible,
    pre_release_bias: preBias,
  };

  if (bundlesPayload.length > 1) {
    return { ...base, bundles: bundlesPayload };
  }
  return {
    ...base,
    bundle_key: bundlesPayload[0].bundle_key,
    readings: bundlesPayload[0].readings,
  };
}

async function submitScore({ allowImplausible = false } = {}) {
  let payload;
  try {
    payload = collectScorePayload({ allowImplausible });
  } catch (err) {
    showToast(err.message, "error");
    return;
  }

  const calcBtn = $("btn-calculate");
  calcBtn.disabled = true;
  calcBtn.textContent = "Menghitung...";

  try {
    const data = await apiFetchJson("/api/score", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    state.lastScorePayload = payload;
    state.lastScoreResponse = data;
    renderScoringOutput(data);
    showToast("Sinyal XAUUSD dihitung dengan presisi Decimal.", "success", 2600);

    // Kirim otomatis ke Telegram bila diaktifkan & bukan Mode Latihan (Dry-Run)
    if (state.autoTelegramPref && !$("chk-dry-run").checked) {
      requestTelegramSend("score");
    }
  } catch (err) {
    if (err.status === 422 && err.payload?.detail?.code === "PLAUSIBILITY_CONFIRMATION_REQUIRED") {
      openPlausibilityModal(err.payload.detail.alerts || []);
    } else {
      showToast(err.message, "error");
    }
  } finally {
    calcBtn.disabled = false;
    calcBtn.textContent = "Hitung Sinyal XAUUSD";
  }
}

function openPlausibilityModal(alerts) {
  const dialog = $("dialog-plausibility");
  $("plaus-alerts-list").innerHTML = alerts
    .map((a) => `<li>${escapeHtml(a.message)}</li>`)
    .join("");
  dialog.showModal();
}

function renderConfluenceHtml(confluence) {
  if (!confluence) return "";
  let cardClass = "confluence-card";
  let pillClass = "pill-slate";
  if (confluence.tag_key === "HIGH_CONFLUENCE") {
    cardClass += " conf-high";
    pillClass = "pill-green";
  } else if (confluence.tag_key === "MAXIMUM_SURPRISE") {
    cardClass += " conf-surprise";
    pillClass = "pill-violet";
  }
  return `
    <div class="${cardClass}">
      <span class="pill ${pillClass}">${escapeHtml(confluence.tag)}</span>
      <span class="confluence-msg">${escapeHtml(confluence.message)}</span>
    </div>
  `;
}

function renderScoringOutput(data) {
  $("result-empty").hidden = true;
  $("result-content").hidden = false;

  const crossPanel = $("cross-bundle-panel");
  if (data.cross_bundle) {
    crossPanel.hidden = false;
    crossPanel.className = `signal-banner tone-${data.cross_bundle.tone}`;
    const warnsHtml = (data.cross_bundle.warnings || [])
      .map((w) => `<div class="inline-alert">! ${escapeHtml(w)}</div>`)
      .join("");
    const crossGuidanceHtml =
      data.cross_bundle.status_key === "CROSS_CONFLICT"
        ? `<p class="conflict-guidance-note">${escapeHtml(POST_15M_CONFLICT_NOTE)}</p>`
        : "";
    crossPanel.innerHTML = `
      <div class="signal-headline">STATUS LINTAS-PAKET [SERENTAK]: ${escapeHtml(data.cross_bundle.status)}</div>
      <p class="signal-subline">${escapeHtml(
        data.cross_bundle.conflict_summary || "Kedua paket serentak telah dievaluasi."
      )}</p>
      ${warnsHtml ? `<div class="inline-alerts">${warnsHtml}</div>` : ""}
      ${crossGuidanceHtml}
    `;
  } else {
    crossPanel.hidden = true;
    crossPanel.innerHTML = "";
  }

  const listEl = $("scored-results-list");
  listEl.innerHTML = data.results
    .map((res, idx) => {
      const dryTag = data.dry_run ? " [MODE LATIHAN]" : "";
      const alerts = [...(res.conflict_reasons || []), ...(res.warnings || [])];
      const alertsHtml = alerts.length
        ? `<div class="inline-alerts">${alerts
            .map((a) => `<div class="inline-alert">! ${escapeHtml(a)}</div>`)
            .join("")}</div>`
        : "";
      const normHtml = (res.normalization_notes || []).length
        ? `<div class="inline-alerts">${res.normalization_notes
            .map((n) => `<div class="inline-alert inline-alert-cyan">* ${escapeHtml(n)}</div>`)
            .join("")}</div>`
        : "";

      const compRows = res.components
        .map((c) => {
          let zClass = "z-zero";
          let zDisp = "-";
          if (c.is_active && c.z_score_signed !== null) {
            const zNum = Number(c.z_score);
            zClass = zNum > 0 ? "z-pos" : zNum < 0 ? "z-neg" : "z-zero";
            zDisp = `${c.z_score_signed}${c.was_capped ? " (BATAS)" : ""}`;
          }
          const prevRev =
            c.old_previous !== null || c.revised_previous !== null
              ? `${c.old_previous_display} → ${c.revised_previous_display}`
              : "-";
          return `
            <tr>
              <th scope="row">${escapeHtml(c.display_name)}</th>
              <td data-label="Aktual" class="num mono">${escapeHtml(c.actual_display)}</td>
              <td data-label="Forecast" class="num mono">${escapeHtml(c.forecast_display)}</td>
              <td data-label="Prev → Rev" class="num mono">${escapeHtml(prevRev)}</td>
              <td data-label="Z-Score" class="num mono ${zClass}">${escapeHtml(zDisp)}</td>
              <td data-label="Bobot" class="num mono">${escapeHtml(c.weight_pct)}%</td>
            </tr>
          `;
        })
        .join("");

      return `
        <article class="scored-item">
          <div class="signal-banner tone-${escapeHtml(res.signal_tone)}">
            <div class="signal-headline">${escapeHtml(res.signal_bias)}${escapeHtml(dryTag)}</div>
            <p class="signal-subline">
              <strong>${escapeHtml(res.bundle_name)}</strong> &bull;
              Skor Akhir: <strong class="mono">${escapeHtml(res.final_composite_signed)}</strong> &bull;
              Kekuatan: <strong>${escapeHtml(res.magnitude_label)}</strong>
            </p>
            <p class="field-hint" style="margin-top:0.25rem;color:var(--text-secondary);">
              ${escapeHtml(res.market_regime_label)}
              (SELL &gt;= +${escapeHtml(res.regime_bearish_threshold)} | BUY &lt;= -${escapeHtml(res.regime_bullish_threshold)})
              &bull; ${escapeHtml(res.timestamp_wib)}
            </p>
            ${
              res.signal_key === "CONFLICT"
                ? `<p class="conflict-guidance-note">${escapeHtml(POST_15M_CONFLICT_NOTE)}</p>`
                : ""
            }
          </div>

          ${renderConfluenceHtml(res.confluence)}

          <div class="score-metrics">
            <div class="metric-tile">
              <span class="metric-label">Komposit Primer</span>
              <span class="metric-value mono">${escapeHtml(res.primary_composite_signed)}</span>
            </div>
            <div class="metric-tile">
              <span class="metric-label">Efek Revisi</span>
              <span class="metric-value mono">${escapeHtml(res.revision_contribution_signed)}</span>
            </div>
            <div class="metric-tile">
              <span class="metric-label">Komposit Mentah</span>
              <span class="metric-value mono">${escapeHtml(res.raw_composite_signed)}</span>
            </div>
            <div class="metric-tile">
              <span class="metric-label">Pengali Aktif</span>
              <span class="metric-value mono">${escapeHtml(res.macro_multiplier)}x</span>
            </div>
          </div>

          ${alertsHtml}
          ${normHtml}

          <div tabindex="0" role="region" aria-label="Rincian Komponen Paket ${idx + 1}" class="table-wrapper">
            <table class="data-table">
              <thead>
                <tr>
                  <th scope="col">Indikator</th>
                  <th scope="col" class="num">Aktual</th>
                  <th scope="col" class="num">Forecast</th>
                  <th scope="col" class="num">Prev &rarr; Rev</th>
                  <th scope="col" class="num">Z-Score</th>
                  <th scope="col" class="num">Bobot</th>
                </tr>
              </thead>
              <tbody>${compRows}</tbody>
            </table>
          </div>
        </article>
      `;
    })
    .join("");

  renderInteractiveChecklist(data.checklist || state.metadata?.checklist || []);

  const saveBtn = $("btn-save-journal");
  saveBtn.disabled = Boolean(data.dry_run);
  saveBtn.textContent = data.dry_run ? "Simpan Diblokir (Dry-Run)" : "Simpan ke Jurnal";
}

function renderInteractiveChecklist(items) {
  const container = $("checklist-items");
  const cleanLabels = items.map((line) => line.replace(/^\[[ xX]\]\s*/, ""));
  container.innerHTML = cleanLabels
    .map((label, i) => {
      const lowLabel = label.toLowerCase();
      const tvSpec = TRADINGVIEW_LINKS.find((t) => lowLabel.includes(t.match));
      const tvLinkHtml = tvSpec
        ? `<a class="tv-link-chip" href="${escapeHtml(tvSpec.url)}" target="_blank" rel="noopener noreferrer" title="Buka chart ${escapeHtml(tvSpec.label.replace(" ↗", ""))} di TradingView">${escapeHtml(tvSpec.label)}</a>`
        : "";
      return `
      <div class="check-item" id="chk-wrap-${i}">
        <label class="check-item-label">
          <input type="checkbox" class="pre-exec-check" data-check-idx="${i}">
          <span>${escapeHtml(label)}</span>
        </label>
        ${tvLinkHtml}
      </div>
    `;
    })
    .join("");

  container.querySelectorAll(".tv-link-chip").forEach((link) => {
    link.addEventListener("click", (e) => {
      e.stopPropagation();
    });
  });

  const updateProgress = () => {
    const all = Array.from(container.querySelectorAll(".pre-exec-check"));
    const done = all.filter((c) => c.checked).length;
    const pill = $("checklist-progress");
    pill.textContent = `${done} / ${all.length} Selesai`;
    pill.className = done === all.length && all.length > 0 ? "pill pill-green" : "pill pill-slate";
    all.forEach((c) => c.closest(".check-item")?.classList.toggle("checked", c.checked));
  };
  container.querySelectorAll(".pre-exec-check").forEach((box) => box.addEventListener("change", updateProgress));
  updateProgress();
}

// ============================================================================
// Pengiriman Telegram + PIN Modal
// ============================================================================
function requestTelegramSend(mode = "score") {
  if ($("chk-dry-run").checked) {
    showToast("Mode Latihan (Dry-Run) aktif: pengiriman Telegram diblokir.", "warning");
    return;
  }
  if (mode === "score" && !state.lastScorePayload) {
    showToast("Hitung sinyal terlebih dahulu sebelum mengirim ke Telegram.", "warning");
    return;
  }
  state.pendingTelegramMode = mode;
  if (state.health?.pin_required) {
    $("input-access-pin").value = "";
    $("dialog-pin").showModal();
  } else {
    dispatchTelegramNotification(mode, "");
  }
}

async function dispatchTelegramNotification(mode, accessPin) {
  const headers = { "Content-Type": "application/json" };
  if (accessPin) headers["X-Access-Pin"] = accessPin;
  const body =
    mode === "test"
      ? { mode: "test", dry_run: $("chk-dry-run").checked }
      : { mode: "score", ...state.lastScorePayload, allow_implausible: true };

  try {
    const res = await apiFetchJson("/api/notify/telegram", {
      method: "POST",
      headers,
      body: JSON.stringify(body),
    });
    if (res.sent) {
      showToast(
        mode === "test"
          ? "Berhasil! Pesan tes terkirim ke Telegram Anda."
          : res.message || "Sinyal berhasil terkirim ke Telegram.",
        "success"
      );
    } else if (res.dry_run) {
      showToast(res.message, "warning");
    } else {
      const detail = res.error || res.message || "Telegram tidak terkirim.";
      const isMissingEnv = /belum diisi|belum dikonfigurasi/i.test(detail);
      const envHint = isMissingEnv
        ? state.health?.is_vercel
          ? " Tambahkan TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID di Vercel Project Settings lalu Redeploy."
          : " Isi TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID di file .env lokal Anda."
        : "";
      showToast(`${detail}${envHint}`, "error", 6000);
    }
  } catch (err) {
    if (err.status === 401) {
      showToast("PIN akses salah atau ditolak. Periksa APP_ACCESS_PIN Anda.", "error", 5200);
    } else {
      showToast(`Gagal mengirim ke Telegram: ${err.message}`, "error", 5200);
    }
  }
}

function loadAutoTelegramPref() {
  try {
    state.autoTelegramPref = window.localStorage.getItem(AUTO_TELEGRAM_STORAGE_KEY) === "true";
  } catch {
    state.autoTelegramPref = false;
  }
  syncAutoTelegramToggleUi();
}

function syncAutoTelegramToggleUi() {
  const chk = $("chk-auto-telegram");
  const hint = $("auto-tg-hint");
  const dryRun = $("chk-dry-run").checked;
  if (!chk) return;
  if (dryRun) {
    chk.checked = false;
    chk.disabled = true;
    hint.textContent = "Dinonaktifkan sementara karena Mode Latihan (Dry-Run) aktif.";
  } else {
    chk.disabled = false;
    chk.checked = Boolean(state.autoTelegramPref);
    hint.textContent = state.autoTelegramPref
      ? "Aktif: sinyal akan otomatis dikirim ke Telegram setiap kali dihitung."
      : "Otomatis dinonaktifkan saat Mode Latihan (Dry-Run) aktif.";
  }
}

function openTelegramStatusModal() {
  const h = state.health;
  const summaryEl = $("tg-status-summary");
  const listEl = $("tg-env-status-list");
  if (!h) {
    summaryEl.textContent = "Status server belum tersedia. Muat ulang halaman.";
    listEl.innerHTML = "";
    $("dialog-telegram-status").showModal();
    return;
  }

  const envMap = h.telegram_env_status || {};
  const runtimeLabel = h.is_vercel ? "Vercel Production" : "Server Lokal";
  summaryEl.textContent = h.telegram_configured
    ? `Bot Telegram AKTIF di ${runtimeLabel}. Notifikasi manual & otomatis siap digunakan.`
    : `Bot Telegram belum aktif di ${runtimeLabel}. Lengkapi Environment Variables di bawah lalu Redeploy.`;

  const rows = [
    ["TELEGRAM_BOT_TOKEN", Boolean(envMap.TELEGRAM_BOT_TOKEN), "Token dari @BotFather"],
    ["TELEGRAM_CHAT_ID", Boolean(envMap.TELEGRAM_CHAT_ID), "Chat ID tujuan alert"],
    ["TELEGRAM_ENABLED", Boolean(envMap.TELEGRAM_ENABLED), "Sakelar kirim notifikasi"],
    ["APP_ACCESS_PIN", Boolean(envMap.APP_ACCESS_PIN), "Proteksi tombol Telegram Web"],
    ["CRON_SECRET", Boolean(envMap.CRON_SECRET), "Otomasi GitHub Actions"],
  ];

  listEl.innerHTML = rows
    .map(
      ([name, ok, desc]) => `
        <li class="env-status-item">
          <div>
            <div class="env-status-name">${escapeHtml(name)}</div>
            <div class="comp-meta-sub">${escapeHtml(desc)}</div>
          </div>
          <span class="pill ${ok ? "pill-green" : "pill-amber"}">${ok ? "Terpasang" : "Belum Diset"}</span>
        </li>
      `
    )
    .join("");

  $("dialog-telegram-status").showModal();
}

// ============================================================================
// Tab 2: Jadwal Berita USD & Pre-Fill Otomatis
// ============================================================================
function impactBadgeHtml(category, label) {
  if (category === "QUALITATIVE_HIGH") return `<span class="pill pill-violet">${escapeHtml(label)}</span>`;
  if (category === "NUMERIC_BUNDLE") return `<span class="pill pill-red">${escapeHtml(label)}</span>`;
  if (category === "BANK_HOLIDAY" || category === "SECONDARY_MACRO") {
    return `<span class="pill pill-amber">${escapeHtml(label)}</span>`;
  }
  return `<span class="pill pill-slate">${escapeHtml(label)}</span>`;
}

function updateThinLiquidityBanner(detected, alertText, detectedHolidays = []) {
  const banner = $("thin-liquidity-banner");
  if (detected && alertText) {
    let display = alertText;
    if (Array.isArray(detectedHolidays) && detectedHolidays.length > 0) {
      const holList = detectedHolidays
        .map((h) => `${h.country} ${h.title} (${h.horizon_label} • ${h.timestamp_wib})`)
        .join(", ");
      display = `Terdeteksi libur bank 48 jam: ${holList}. Spread rawan melebar — disarankan regime Likuiditas Tipis (±0.90).`;
    }
    $("thin-liquidity-text").textContent = display;
    banner.hidden = false;
  } else {
    banner.hidden = true;
  }
}

async function loadUsdSchedule(forceRefresh = false) {
  const showAll = $("chk-show-all-usd").checked;
  const tbody = $("usd-schedule-tbody");
  tbody.innerHTML = `<tr><td colspan="7" class="table-placeholder">Mengambil jadwal berita USD...</td></tr>`;

  try {
    const data = await apiFetchJson(
      `/api/schedule/usd?show_all=${showAll}&force_refresh=${forceRefresh}`
    );
    state.usdSchedule = data;
    updateThinLiquidityBanner(
      data.thin_liquidity_detected,
      data.thin_liquidity_alert,
      data.detected_holidays
    );
    // Segarkan auto-hint ADP pada Pilar Tenaga Kerja bila tersedia
    if (state.activePillarKey === "LABOR") renderPrereleasePanel();

    const cacheTxt = data.from_cache ? (data.is_stale_cache ? "CACHE LAMA" : "CACHE") : "LIVE";
    $("usd-schedule-meta").textContent =
      `Provider: ${data.provider.toUpperCase()} (${cacheTxt})` +
      (data.fetched_at_wib ? ` • Pembaruan: ${data.fetched_at_wib}` : "");

    const warnBox = $("usd-warnings-box");
    warnBox.hidden = !data.warnings?.length;
    warnBox.innerHTML = (data.warnings || [])
      .map((w) => `<div class="inline-alert">! ${escapeHtml(w)}</div>`)
      .join("");

    const concBox = $("usd-concurrent-box");
    concBox.hidden = !data.concurrent_warnings?.length;
    concBox.innerHTML = (data.concurrent_warnings || [])
      .map((w) => `<div class="inline-alert">! ${escapeHtml(w)}</div>`)
      .join("");

    if (!data.events.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="table-placeholder">Tidak ada jadwal berita USD relevan XAUUSD pada periode ini.</td></tr>`;
    } else {
      tbody.innerHTML = data.events
        .map((evt) => {
          const isAllDay = evt.is_all_day || evt.category === "BANK_HOLIDAY";
          const timeHtml = isAllDay
            ? `<div><strong>Sepanjang Hari (All Day)</strong></div>`
            : `<div>${escapeHtml(evt.timestamp_wib.replace(":00 WIB", " WIB"))}</div>
               <div class="comp-meta-sub">${escapeHtml(evt.timestamp_et.replace(":00 ", " "))}</div>`;

          const serentakBadge = evt.is_concurrent
            ? ` <span class="pill pill-amber">[SERENTAK]</span>`
            : "";
          const enrichedNote = evt.enriched_from
            ? `<div class="comp-meta-sub">Dilengkapi dari ${escapeHtml(evt.enriched_from)}</div>`
            : "";
          const canLoad = evt.category === "NUMERIC_BUNDLE" && evt.bundle_key;
          const loadBtn = canLoad
            ? `<button type="button" class="btn btn-secondary btn-xs btn-load-event" data-bundle="${escapeHtml(
                evt.bundle_key
              )}" data-concurrent="${escapeHtml((evt.concurrent_bundles || []).join(","))}">Muat ke Kalkulator</button>`
            : `<span class="comp-meta-sub">${evt.category === "QUALITATIVE_HIGH" ? "Event-Risk" : "-"}</span>`;

          return `
            <tr>
              <th scope="row" class="mono">${timeHtml}</th>
              <td data-label="Berita USD">
                <div><strong>${escapeHtml(evt.title)}</strong>${serentakBadge}</div>
                ${enrichedNote}
              </td>
              <td data-label="Dampak XAU">${impactBadgeHtml(evt.category, evt.xau_impact_label)}</td>
              <td data-label="Aktual" class="num mono">${escapeHtml(evt.actual_raw)}</td>
              <td data-label="Fcst / Prev" class="num mono">${escapeHtml(evt.forecast_raw)} / ${escapeHtml(evt.previous_raw)}</td>
              <td data-label="Paket"><span class="pill pill-cyan">${escapeHtml(evt.bundle_short_label)}</span></td>
              <td data-label="Aksi">${loadBtn}</td>
            </tr>
          `;
        })
        .join("");

      tbody.querySelectorAll(".btn-load-event").forEach((btn) => {
        btn.addEventListener("click", () => {
          const bKey = btn.dataset.bundle;
          const concurrent = (btn.dataset.concurrent || "")
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean);
          loadBundleFromScheduleIntoWorkstation(bKey, concurrent);
        });
      });
    }

    const notes = [];
    if (data.hidden_ignored_count > 0) {
      notes.push(
        `${data.hidden_ignored_count} berita kebisingan non-XAUUSD (Crude Oil/Gas/energi) disembunyikan.`
      );
    }
    notes.push("Event Kualitatif (FOMC/FED) ditampilkan sebagai event-risk dan tidak dihitung dengan Z-Score numerik.");
    $("usd-schedule-footer").textContent = notes.join(" ");
  } catch (err) {
    tbody.innerHTML = `<tr><td colspan="7" class="table-placeholder">Gagal memuat jadwal: ${escapeHtml(err.message)}</td></tr>`;
    showToast(`Gagal memuat jadwal USD: ${err.message}`, "error");
  }
}

function buildPrefillMapFromSchedule(schedule, bundleKeys) {
  const prefill = {};
  const fallbackPast = {};
  if (!schedule?.events?.length) return prefill;

  const targetIndicators = new Set();
  for (const bk of bundleKeys) {
    const spec = findBundleSpec(bk);
    if (spec) spec.components.forEach((c) => targetIndicators.add(c.indicator_key));
    else if (bk.startsWith("SINGLE_RELEASE:")) targetIndicators.add(bk.split(":")[1]);
  }

  const graceCutoffMs = Date.now() - 2 * 60 * 60 * 1000;
  for (const evt of schedule.events) {
    if (!evt.indicator_key || !targetIndicators.has(evt.indicator_key)) continue;
    const entry = {
      actual: evt.actual ?? "",
      forecast: evt.forecast ?? "",
      old_previous: evt.previous ?? "",
      revised_previous: evt.revised_previous ?? evt.previous ?? "",
    };
    const evtMs = Date.parse(evt.timestamp_utc);
    if (!Number.isNaN(evtMs) && evtMs >= graceCutoffMs) {
      if (!(evt.indicator_key in prefill)) prefill[evt.indicator_key] = entry;
    } else {
      fallbackPast[evt.indicator_key] = entry;
    }
  }
  for (const [k, v] of Object.entries(fallbackPast)) {
    if (!(k in prefill)) prefill[k] = v;
  }
  return prefill;
}

function loadBundleFromScheduleIntoWorkstation(primaryBundleKey, concurrentBundles = []) {
  const distinct = Array.from(new Set([primaryBundleKey, ...concurrentBundles])).filter((k) =>
    Boolean(findBundleSpec(k))
  );
  const prefillMap = buildPrefillMapFromSchedule(state.usdSchedule, distinct);

  if (distinct.length >= 2) {
    $("select-bundle-1").value = distinct[0];
    $("select-bundle-2").value = distinct[1];
    setEvalMode("simultaneous", { prefillMap });
  } else {
    const targetPillar = getPillarForBundle(primaryBundleKey) || state.activePillarKey;
    state.evalMode = "pillar";
    document.querySelectorAll(".seg-btn").forEach((btn) => {
      btn.setAttribute("aria-pressed", btn.dataset.mode === "pillar" ? "true" : "false");
    });
    $("pillar-selector-wrap").hidden = false;
    $("pillar-bundles-bar").hidden = false;
    $("simultaneous-selector-wrap").hidden = true;
    $("single-selector-wrap").hidden = true;
    selectPillar(targetPillar, { bundleKey: primaryBundleKey, prefillMap });
  }

  activateTab("tab-workstation");
  showToast(
    distinct.length >= 2
      ? `Paket serentak (${distinct.join(" + ")}) dimuat & Peta Ambang diperbarui.`
      : `Pilar & paket ${primaryBundleKey} dimuat dengan pre-fill & Peta Ambang live.`,
    "success"
  );
}

async function handlePrefillFromScheduleClick() {
  const btn = $("btn-prefill-schedule");
  btn.disabled = true;
  try {
    if (!state.usdSchedule) await loadUsdSchedule(false);
    const specs = getActiveBundleSpecsForForm();
    const keys = specs.map((s) => s.key);
    const prefillMap = buildPrefillMapFromSchedule(state.usdSchedule, keys);
    const foundCount = Object.keys(prefillMap).length;
    renderCalculatorInputs(prefillMap);
    scheduleThresholdUpdate(true);
    if (foundCount > 0) {
      showToast(`Berhasil mengisi otomatis ${foundCount} indikator & Peta Ambang live.`, "success");
    } else {
      showToast("Belum ada jadwal minggu ini untuk paket terpilih; ketik Forecast secara manual.", "warning");
    }
  } finally {
    btn.disabled = false;
  }
}

// ============================================================================
// Tab 3: Radar Berita Non-USD (Read-Only)
// ============================================================================
function renderRadarCurrencyPills() {
  const currencies = ["ALL", ...(state.metadata?.non_usd_currencies || []).map((c) => c.currency)];
  const bar = $("radar-currency-pills");
  bar.innerHTML = currencies
    .map(
      (curr) => `
      <button type="button" class="filter-pill" data-curr="${escapeHtml(curr)}" aria-pressed="${
        curr === state.radarCurrency ? "true" : "false"
      }">${curr === "ALL" ? "SEMUA" : escapeHtml(curr)}</button>
    `
    )
    .join("");
  bar.querySelectorAll(".filter-pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      state.radarCurrency = pill.dataset.curr;
      renderRadarCurrencyPills();
      loadNonUsdRadar(false);
    });
  });
}

async function loadNonUsdRadar(forceRefresh = false) {
  const includeMedium = $("chk-radar-medium").checked;
  const tbody = $("radar-tbody");
  tbody.innerHTML = `<tr><td colspan="7" class="table-placeholder">Mengambil Radar Berita Non-USD...</td></tr>`;

  try {
    const data = await apiFetchJson(
      `/api/schedule/radar?include_medium=${includeMedium}&currency=${encodeURIComponent(
        state.radarCurrency
      )}&force_refresh=${forceRefresh}`
    );
    state.radarData = data;
    const cacheTxt = data.from_cache ? (data.is_stale_cache ? "CACHE LAMA" : "CACHE") : "LIVE";
    $("radar-meta").textContent =
      `Sumber: ${data.provider.toUpperCase()} (${cacheTxt}) • Filter: ${
        data.currency === "ALL" ? "Semua 7 Mata Uang" : data.currency
      }` + (data.fetched_at_wib ? ` • Pembaruan: ${data.fetched_at_wib}` : "");

    const warnBox = $("radar-warnings-box");
    warnBox.hidden = !data.warnings?.length;
    warnBox.innerHTML = (data.warnings || [])
      .map((w) => `<div class="inline-alert">! ${escapeHtml(w)}</div>`)
      .join("");

    if (!data.events.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="table-placeholder">Tidak ada berita Non-USD untuk filter saat ini.</td></tr>`;
      return;
    }

    tbody.innerHTML = data.events
      .map((evt) => {
        const impClass = evt.impact_label_id === "TINGGI" ? "pill-red" : "pill-amber";
        const pairsHtml = evt.affected_pairs
          .map((p) => `<span class="pair-chip mono">${escapeHtml(p)}</span>`)
          .join("");
        return `
          <tr>
            <th scope="row" class="mono">
              <div>${escapeHtml(evt.timestamp_wib.replace(":00 WIB", " WIB"))}</div>
              <div class="comp-meta-sub">${escapeHtml(evt.timestamp_et.replace(":00 ", " "))}</div>
            </th>
            <td data-label="Mata Uang"><span class="pill pill-cyan">${escapeHtml(evt.currency)}</span></td>
            <td data-label="Berita"><strong>${escapeHtml(evt.title)}</strong></td>
            <td data-label="Dampak"><span class="pill ${impClass}">${escapeHtml(evt.impact_label_id)}</span></td>
            <td data-label="Akt / Fcst / Prev" class="num mono">${escapeHtml(evt.actual_raw)} / ${escapeHtml(evt.forecast_raw)} / ${escapeHtml(evt.previous_raw)}</td>
            <td data-label="Pair Terdampak"><div class="pair-chips">${pairsHtml}</div></td>
            <td data-label="Efek ke XAUUSD">${escapeHtml(evt.xauusd_indirect_effect)}</td>
          </tr>
        `;
      })
      .join("");
  } catch (err) {
    tbody.innerHTML = `<tr><td colspan="7" class="table-placeholder">Gagal memuat radar: ${escapeHtml(err.message)}</td></tr>`;
    showToast(`Gagal memuat Radar Non-USD: ${err.message}`, "error");
  }
}

// ============================================================================
// Tab 4: Jurnal Kalibrasi 19 Kolom (localStorage + Export/Import CSV)
// ============================================================================
function updateUnexportedJournalBadge() {
  const dot = $("journal-unexported-dot");
  const tab = $("tab-journal");
  const count = Number(state.unexportedJournalCount) || 0;
  if (dot) dot.hidden = count <= 0;
  if (tab) {
    if (count > 0) {
      const msg = `Belum diekspor: ${count} entri`;
      tab.title = msg;
      dot?.setAttribute("title", msg);
    } else {
      tab.removeAttribute("title");
    }
  }
}

function setUnexportedJournalCount(nextCount) {
  state.unexportedJournalCount = Math.max(0, Number(nextCount) || 0);
  try {
    window.localStorage.setItem(UNEXPORTED_JOURNAL_STORAGE_KEY, String(state.unexportedJournalCount));
  } catch {
    // Abaikan kuota penuh
  }
  updateUnexportedJournalBadge();
}

function loadJournalFromStorage() {
  try {
    const raw = window.localStorage.getItem(JOURNAL_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    state.journalRows = Array.isArray(parsed) ? parsed : [];
    const rawUnexp = Number(window.localStorage.getItem(UNEXPORTED_JOURNAL_STORAGE_KEY) || "0");
    state.unexportedJournalCount = Number.isFinite(rawUnexp) && rawUnexp > 0 ? rawUnexp : 0;
  } catch {
    state.journalRows = [];
    state.unexportedJournalCount = 0;
  }
  updateUnexportedJournalBadge();
  renderJournalTable();
}

function persistJournalToStorage() {
  try {
    window.localStorage.setItem(JOURNAL_STORAGE_KEY, JSON.stringify(state.journalRows));
  } catch {
    showToast("Gagal menyimpan ke localStorage browser.", "error");
  }
  $("journal-count-badge").textContent = String(state.journalRows.length);
}

function saveCurrentResultToJournal() {
  if (!state.lastScoreResponse) return;
  if (state.lastScoreResponse.dry_run) {
    showToast("Mode Latihan (Dry-Run) aktif: penyimpanan jurnal diblokir.", "warning");
    return;
  }
  const results = state.lastScoreResponse.results || [];
  if (!results.length) return;

  results.forEach((res) => {
    const row = { ...res.journal_row };
    const prefix = res.confluence?.journal_prefix || "";
    if (prefix && !String(row.Execution_Notes || "").includes(prefix)) {
      row.Execution_Notes = row.Execution_Notes ? `${prefix} ${row.Execution_Notes}` : prefix;
    }
    state.journalRows.unshift(row);
  });

  persistJournalToStorage();
  setUnexportedJournalCount(state.unexportedJournalCount + results.length);
  renderJournalTable();
  // Segarkan auto-read CPI/PPI pada Pilar CPI_PPI dan PCE
  if (state.evalMode === "pillar") renderPrereleasePanel();
  showToast(`${results.length} baris sinyal ditambahkan ke Jurnal Kalibrasi.`, "success");
}

function renderJournalTable() {
  $("journal-count-badge").textContent = String(state.journalRows.length);

  const bull = state.journalRows.filter((r) => String(r.Signal_Bias).includes("BULLISH")).length;
  const bear = state.journalRows.filter((r) => String(r.Signal_Bias).includes("BEARISH")).length;
  const conf = state.journalRows.filter((r) => String(r.Signal_Bias).includes("KONFLIK")).length;
  $("journal-stats").innerHTML = `
    <span class="pill pill-slate">Total: ${state.journalRows.length}</span>
    <span class="pill pill-green">Bullish: ${bull}</span>
    <span class="pill pill-red">Bearish: ${bear}</span>
    <span class="pill pill-amber">Konflik: ${conf}</span>
  `;

  const tbody = $("journal-tbody");
  if (!state.journalRows.length) {
    tbody.innerHTML = `<tr><td colspan="10" class="table-placeholder">Belum ada catatan jurnal. Hitung sinyal lalu klik Simpan ke Jurnal.</td></tr>`;
    return;
  }

  tbody.innerHTML = state.journalRows
    .map((row, idx) => {
      const bias = String(row.Signal_Bias || "");
      let sigClass = "pill-slate";
      if (bias.includes("BULLISH")) sigClass = "pill-green";
      else if (bias.includes("BEARISH")) sigClass = "pill-red";
      else if (bias.includes("KONFLIK")) sigClass = "pill-amber";

      return `
        <tr data-j-idx="${idx}">
          <th scope="row" class="mono">
            <div>${escapeHtml(row.Timestamp_WIB || "-")}</div>
            <div class="comp-meta-sub">${escapeHtml(row.Timestamp_ET || "")}</div>
          </th>
          <td data-label="Paket &amp; Regime">
            <div><strong>${escapeHtml(row.Bundle_Name || "-")}</strong></div>
            <div class="comp-meta-sub">${escapeHtml(row.Market_Regime || "")} (${escapeHtml(row.Macro_Multiplier || "1.00")}x)</div>
          </td>
          <td data-label="Skor Akhir" class="num mono"><strong>${escapeHtml(row.Final_Composite || "-")}</strong></td>
          <td data-label="Sinyal">
            <span class="pill ${sigClass}">${escapeHtml(bias)}</span>
            <div class="comp-meta-sub">${escapeHtml(row.Magnitude || "")}</div>
          </td>
          <td data-label="XAU 1m"><input type="text" class="journal-inline-input mono" data-j-field="XAU_Move_1m" placeholder="+45p" value="${escapeHtml(row.XAU_Move_1m || "")}"></td>
          <td data-label="XAU 5m"><input type="text" class="journal-inline-input mono" data-j-field="XAU_Move_5m" placeholder="+110p" value="${escapeHtml(row.XAU_Move_5m || "")}"></td>
          <td data-label="XAU 15m"><input type="text" class="journal-inline-input mono" data-j-field="XAU_Move_15m" placeholder="+180p" value="${escapeHtml(row.XAU_Move_15m || "")}"></td>
          <td data-label="Max Spread"><input type="text" class="journal-inline-input mono" data-j-field="Max_Spread" placeholder="3.2" value="${escapeHtml(row.Max_Spread || "")}"></td>
          <td data-label="Catatan Eksekusi"><input type="text" class="journal-inline-input notes-input" data-j-field="Execution_Notes" placeholder="Catatan kalibrasi..." value="${escapeHtml(row.Execution_Notes || "")}"></td>
          <td data-label="Hapus"><button type="button" class="btn btn-danger-outline btn-xs btn-del-jrow" data-del-idx="${idx}" aria-label="Hapus baris jurnal ${idx + 1}">&times;</button></td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll(".journal-inline-input").forEach((input) => {
    input.addEventListener("change", () => {
      const idx = Number(input.closest("tr").dataset.jIdx);
      const field = input.dataset.jField;
      if (state.journalRows[idx]) {
        state.journalRows[idx][field] = input.value;
        persistJournalToStorage();
      }
    });
  });

  tbody.querySelectorAll(".btn-del-jrow").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.journalRows.splice(Number(btn.dataset.delIdx), 1);
      persistJournalToStorage();
      renderJournalTable();
      showToast("Baris jurnal dihapus.", "info", 2000);
    });
  });
}

async function exportJournalCsv() {
  if (!state.journalRows.length) {
    showToast("Jurnal masih kosong.", "warning");
    return;
  }
  try {
    const response = await fetch("/api/journal/export-csv", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rows: state.journalRows }),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "news_journal.csv";
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    setUnexportedJournalCount(0);
    showToast("news_journal.csv (utf-8-sig, 19 kolom) berhasil diunduh.", "success");
  } catch (err) {
    showToast(`Gagal mengekspor CSV: ${err.message}`, "error");
  }
}

function parseCsvText(csvText) {
  const clean = csvText.replace(/^\uFEFF/, "");
  const rows = [];
  let row = [];
  let field = "";
  let inQuotes = false;

  for (let i = 0; i < clean.length; i += 1) {
    const ch = clean[i];
    if (inQuotes) {
      if (ch === '"' && clean[i + 1] === '"') {
        field += '"';
        i += 1;
      } else if (ch === '"') inQuotes = false;
      else field += ch;
    } else if (ch === '"') inQuotes = true;
    else if (ch === ",") {
      row.push(field);
      field = "";
    } else if (ch === "\r" || ch === "\n") {
      if (ch === "\r" && clean[i + 1] === "\n") i += 1;
      row.push(field);
      if (row.some((c) => c.length > 0)) rows.push(row);
      row = [];
      field = "";
    } else field += ch;
  }
  if (field.length > 0 || row.length > 0) {
    row.push(field);
    if (row.some((c) => c.length > 0)) rows.push(row);
  }
  return rows;
}

function handleImportCsvFile(file) {
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    const matrix = parseCsvText(String(reader.result || ""));
    if (matrix.length < 2) {
      showToast("File CSV kosong atau tidak memiliki data.", "warning");
      return;
    }
    const headers = matrix[0].map((h) => h.trim());
    const expectedCols = state.metadata?.journal_columns || [];
    const imported = [];
    for (let i = 1; i < matrix.length; i += 1) {
      const cells = matrix[i];
      const obj = {};
      headers.forEach((h, colIdx) => {
        obj[h] = cells[colIdx] ?? "";
      });
      expectedCols.forEach((col) => {
        if (!(col in obj)) obj[col] = "";
      });
      imported.push(obj);
    }
    state.journalRows = [...imported, ...state.journalRows];
    persistJournalToStorage();
    renderJournalTable();
    if (state.evalMode === "pillar") renderPrereleasePanel();
    showToast(`Berhasil mengimpor ${imported.length} baris jurnal.`, "success");
  };
  reader.readAsText(file, "utf-8");
}

// ============================================================================
// Bootstrap Aplikasi
// ============================================================================
function populateSecondarySelectors() {
  const bundles = state.metadata.bundles;
  const indicators = state.metadata.indicators;
  const regimes = state.metadata.regimes;

  $("select-bundle-1").innerHTML = bundles
    .map((b) => `<option value="${escapeHtml(b.key)}">${escapeHtml(b.display_name)}</option>`)
    .join("");
  $("select-bundle-2").innerHTML = bundles
    .map((b) => `<option value="${escapeHtml(b.key)}">${escapeHtml(b.display_name)}</option>`)
    .join("");
  $("select-bundle-1").value = "GDP_QOQ_RELEASE";
  $("select-bundle-2").value = "INITIAL_JOBLESS_CLAIMS_RELEASE";

  $("select-single-indicator").innerHTML = indicators
    .map(
      (i) =>
        `<option value="${escapeHtml(i.key)}">${escapeHtml(i.display_name)} (${escapeHtml(i.category)})</option>`
    )
    .join("");

  if (state.health?.thin_liquidity_detected) state.activeRegimeKey = "THIN_LIQUIDITY";
  else if (state.health?.default_regime) state.activeRegimeKey = state.health.default_regime;
  else state.activeRegimeKey = "NORMAL";

  renderRegimeChips();

  if (state.health?.default_multiplier) {
    $("input-multiplier").value = state.health.default_multiplier;
  }
  updateRegimeHintAndGuardrail();
}

async function bootstrap() {
  startDualClock();
  initTabs();
  initDialogClosedByFallback();
  loadPrereleaseStore();
  loadJournalFromStorage();
  loadAutoTelegramPref();
  loadLivePrefs();
  startLiveCountdownTicker();

  // Kontrol Mode Auto-Pantau Live, Fokus Output & Suara Chime
  $("chk-auto-watch").addEventListener("change", (e) => {
    state.autoWatchEnabled = Boolean(e.target.checked);
    try {
      window.localStorage.setItem(AUTO_WATCH_STORAGE_KEY, String(state.autoWatchEnabled));
    } catch {
      // Abaikan kuota penuh
    }
    if (state.autoWatchEnabled) {
      syncLiveWatch({ autoSelect: !state.userPickedBundle, forceRefresh: false });
    } else {
      clearLivePollTimer();
      updateLiveCommandBar(state.liveWatchData);
    }
  });

  $("chk-focus-output").addEventListener("change", (e) => {
    state.focusOutputEnabled = Boolean(e.target.checked);
    try {
      window.localStorage.setItem(FOCUS_OUTPUT_STORAGE_KEY, String(state.focusOutputEnabled));
    } catch {
      // Abaikan kuota penuh
    }
    applyFocusOutputMode(state.focusOutputEnabled);
  });

  $("btn-sync-live-now").addEventListener("click", async () => {
    state.manualDirty = false;
    await Promise.all([
      syncLiveWatch({ autoSelect: !state.userPickedBundle, forceRefresh: true, manualTrigger: true }),
      loadAutoLeadingIndicators({ forceRefresh: false, overwriteManual: false, showToastFeedback: false }),
    ]);
  });

  $("btn-toggle-sound").addEventListener("click", () => {
    state.soundEnabled = !state.soundEnabled;
    try {
      window.localStorage.setItem(SOUND_ENABLED_STORAGE_KEY, String(state.soundEnabled));
    } catch {
      // Abaikan kuota penuh
    }
    syncSoundButtonUi();
    if (state.soundEnabled) playReadyChime();
  });

  $("btn-toggle-qual-guide").addEventListener("click", () => {
    const guide = $("qual-alert-guide");
    const btn = $("btn-toggle-qual-guide");
    const nextHidden = !guide.hidden;
    guide.hidden = nextHidden;
    btn.setAttribute("aria-expanded", String(!nextHidden));
    btn.textContent = nextHidden ? "Lihat Panduan Hawkish/Dovish" : "Tutup Panduan";
  });

  $("prerelease-details").addEventListener("toggle", () => {
    updatePrereleaseSummaryBar();
  });

  $("btn-auto-leading").addEventListener("click", () => {
    loadAutoLeadingIndicators({ forceRefresh: true, overwriteManual: true, showToastFeedback: true });
  });

  // Event handler toggle Kirim Otomatis Telegram & sinkronisasi Dry-Run
  $("chk-auto-telegram").addEventListener("change", (e) => {
    state.autoTelegramPref = Boolean(e.target.checked);
    try {
      window.localStorage.setItem(AUTO_TELEGRAM_STORAGE_KEY, String(state.autoTelegramPref));
    } catch {
      // Abaikan kuota penuh
    }
    syncAutoTelegramToggleUi();
  });
  $("chk-dry-run").addEventListener("change", syncAutoTelegramToggleUi);

  $("badge-telegram").addEventListener("click", openTelegramStatusModal);
  $("btn-modal-test-tg").addEventListener("click", () => {
    $("dialog-telegram-status").close("close");
    requestTelegramSend("test");
  });

  // Segmented mode switch
  document.querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.manualDirty = false;
      setEvalMode(btn.dataset.mode);
    });
  });

  $("select-bundle-1").addEventListener("change", () => {
    renderCalculatorInputs();
    scheduleThresholdUpdate(true);
  });
  $("select-bundle-2").addEventListener("change", () => {
    renderCalculatorInputs();
    scheduleThresholdUpdate(true);
  });
  $("select-single-indicator").addEventListener("change", () => {
    renderCalculatorInputs();
    scheduleThresholdUpdate(true);
  });
  $("input-multiplier").addEventListener("input", updateRegimeHintAndGuardrail);
  $("chk-force-multiplier").addEventListener("change", () => scheduleThresholdUpdate(true));

  $("btn-reset-prerelease").addEventListener("click", () => {
    delete state.prereleaseStore[state.activePillarKey];
    savePrereleaseStore();
    renderPrereleasePanel();
    showToast("Data pendukung pra-rilis untuk pilar ini telah direset.", "info", 2200);
  });

  $("score-form").addEventListener("submit", (event) => {
    event.preventDefault();
    submitScore({ allowImplausible: false });
  });
  $("btn-reset-form").addEventListener("click", () => {
    state.manualDirty = false;
    if ($("tahap2-live-badge")) $("tahap2-live-badge").hidden = true;
    renderCalculatorInputs();
    scheduleThresholdUpdate(true);
    showToast("Input kalkulator direset.", "info", 1800);
  });
  $("btn-prefill-schedule").addEventListener("click", handlePrefillFromScheduleClick);
  $("btn-save-journal").addEventListener("click", saveCurrentResultToJournal);
  $("btn-send-telegram").addEventListener("click", () => requestTelegramSend("score"));

  $("btn-apply-thin-regime").addEventListener("click", () => {
    state.userPickedRegime = true;
    setActiveRegime("THIN_LIQUIDITY");
    activateTab("tab-workstation");
    showToast("Regime Likuiditas Tipis (±0.90) diaktifkan.", "warning");
  });

  $("chk-show-all-usd").addEventListener("change", () => loadUsdSchedule(false));
  $("btn-refresh-usd").addEventListener("click", () => loadUsdSchedule(true));
  $("chk-radar-medium").addEventListener("change", () => loadNonUsdRadar(false));
  $("btn-refresh-radar").addEventListener("click", () => loadNonUsdRadar(true));

  $("btn-export-csv").addEventListener("click", exportJournalCsv);
  $("input-import-csv").addEventListener("change", (e) => {
    handleImportCsvFile(e.target.files?.[0]);
    e.target.value = "";
  });
  $("btn-clear-journal").addEventListener("click", () => {
    if (!state.journalRows.length) {
      showToast("Jurnal sudah kosong.", "info");
      return;
    }
    $("dialog-clear-journal").showModal();
  });

  // Native <dialog> close listeners (reset returnValue setiap close)
  const plausDialog = $("dialog-plausibility");
  plausDialog.addEventListener("close", () => {
    const choice = plausDialog.returnValue;
    plausDialog.returnValue = "";
    if (choice === "confirm") submitScore({ allowImplausible: true });
  });

  const pinDialog = $("dialog-pin");
  pinDialog.addEventListener("close", () => {
    const choice = pinDialog.returnValue;
    pinDialog.returnValue = "";
    if (choice === "submit") {
      const pin = $("input-access-pin").value.trim();
      $("input-access-pin").value = "";
      if (!pin) {
        showToast("PIN akses tidak boleh kosong.", "warning");
        return;
      }
      dispatchTelegramNotification(state.pendingTelegramMode, pin);
    }
  });

  const clearDialog = $("dialog-clear-journal");
  clearDialog.addEventListener("close", () => {
    const choice = clearDialog.returnValue;
    clearDialog.returnValue = "";
    if (choice === "delete") {
      state.journalRows = [];
      persistJournalToStorage();
      setUnexportedJournalCount(0);
      renderJournalTable();
      if (state.evalMode === "pillar") renderPrereleasePanel();
      showToast("Seluruh catatan jurnal berhasil dihapus.", "info");
    }
  });

  try {
    const [bundlesMeta, pillarsMeta, health] = await Promise.all([
      apiFetchJson("/api/bundles"),
      apiFetchJson("/api/pillars"),
      apiFetchJson("/api/health"),
    ]);
    state.metadata = bundlesMeta;
    state.pillarsMeta = pillarsMeta;
    state.health = health;

    const rtBadge = $("badge-runtime");
    rtBadge.innerHTML = `<span class="dot dot-cyan"></span><span>${
      health.is_vercel ? `Vercel v${escapeHtml(health.version)}` : `Lokal v${escapeHtml(health.version)}`
    }</span>`;

    const tgBadge = $("badge-telegram");
    tgBadge.innerHTML = `<span class="dot ${health.telegram_configured ? "dot-green" : "dot-amber"}"></span><span>${
      health.telegram_configured ? "Telegram Aktif" : "Telegram Off"
    }</span>`;
    tgBadge.title = health.telegram_configured
      ? "Telegram Aktif — klik untuk melihat status konfigurasi & otomasi"
      : "Telegram Belum Aktif — klik untuk melihat daftar Environment Variables yang perlu diisi";

    $("badge-pin").hidden = !health.pin_required;

    updateThinLiquidityBanner(
      health.thin_liquidity_detected,
      health.thin_liquidity_alert,
      health.detected_holidays
    );
    populateSecondarySelectors();
    renderRadarCurrencyPills();
    selectPillar("LABOR", { bundleKey: "NFP_BUNDLE" });

    // Jalankan Auto-Pantau Live terlebih dahulu (memanaskan cache), lalu auto-isi Tahap 1 tanpa hit HTTP ganda
    if (state.autoWatchEnabled) {
      await syncLiveWatch({ autoSelect: true, forceRefresh: false });
      await loadAutoLeadingIndicators({ forceRefresh: false, overwriteManual: false });
    } else {
      updateLiveCommandBar(null);
      await loadAutoLeadingIndicators({ forceRefresh: false, overwriteManual: false });
    }
  } catch (err) {
    showToast(`Gagal menginisialisasi workstation: ${err.message}`, "error", 6000);
  }
}

document.addEventListener("DOMContentLoaded", bootstrap);
