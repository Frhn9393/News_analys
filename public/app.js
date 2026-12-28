/* ============================================================================
   Sistem Analisis Berita Ekonomi XAUUSD (Gold) — Frontend Dashboard Script
   ============================================================================ */

"use strict";

const JOURNAL_STORAGE_KEY = "xauusd_calibration_journal_v1";

const state = {
  health: null,
  metadata: null, // { bundles, indicators, regimes, checklist, non_usd_currencies, journal_columns }
  usdSchedule: null,
  radarData: null,
  radarCurrency: "ALL",
  lastScorePayload: null,
  lastScoreResponse: null,
  journalRows: [],
  pendingTelegramMode: "score",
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

function showToast(message, type = "info", durationMs = 4200) {
  const region = $("toast-region");
  if (!region) return;
  const el = document.createElement("div");
  el.className = `toast toast-${type}`;
  el.textContent = message;
  region.appendChild(el);
  window.setTimeout(() => {
    el.remove();
  }, durationMs);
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
// Jam Live WIB & ET (EST/EDT otomatis melalui Intl TimeZone)
// ============================================================================
function startDualClock() {
  const fmtWib = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta",
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
  const fmtEt = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
    timeZoneName: "short",
  });

  const tick = () => {
    const now = new Date();
    $("clock-wib").textContent = `${fmtWib.format(now)} WIB`;
    $("clock-et").textContent = fmtEt.format(now);
  };
  tick();
  window.setInterval(tick, 1000);
}

// ============================================================================
// Navigasi Tab Aksesibel (Keyboard Arrow Keys + Focus)
// ============================================================================
const TAB_MAP = [
  { tabId: "tab-calculator", panelId: "panel-calculator" },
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

// ============================================================================
// Fallback closedby="any" untuk Browser Tanpa HTMLDialogElement.closedBy
// ============================================================================
function initDialogClosedByFallback() {
  if ("closedBy" in HTMLDialogElement.prototype) return;
  const isOutside = (e, dialog) => {
    const rect = dialog.getBoundingClientRect();
    return (
      e.clientX < rect.left ||
      e.clientX > rect.right ||
      e.clientY < rect.top ||
      e.clientY > rect.bottom
    );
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
// Inisialisasi Metadata, Health & Form Kalkulator
// ============================================================================
function findBundleSpec(bundleKey) {
  return state.metadata?.bundles.find((b) => b.key === bundleKey) || null;
}

function findIndicatorSpec(indKey) {
  return state.metadata?.indicators.find((i) => i.key === indKey) || null;
}

function findRegimeSpec(regimeKey) {
  return state.metadata?.regimes.find((r) => r.key === regimeKey) || null;
}

function populateSelectors() {
  const bundles = state.metadata.bundles;
  const indicators = state.metadata.indicators;
  const regimes = state.metadata.regimes;

  const sel1 = $("select-bundle-1");
  const sel2 = $("select-bundle-2");
  const selSingle = $("select-single-indicator");
  const selRegime = $("select-regime");

  sel1.innerHTML = bundles
    .map((b) => `<option value="${escapeHtml(b.key)}">${escapeHtml(b.display_name)}</option>`)
    .join("");
  sel2.innerHTML = bundles
    .map((b) => `<option value="${escapeHtml(b.key)}">${escapeHtml(b.display_name)}</option>`)
    .join("");

  sel1.value = "CPI_BUNDLE";
  sel2.value = "INITIAL_JOBLESS_CLAIMS_RELEASE";

  selSingle.innerHTML = indicators
    .map(
      (i) =>
        `<option value="${escapeHtml(i.key)}">${escapeHtml(i.display_name)} (${escapeHtml(i.category)})</option>`
    )
    .join("");

  selRegime.innerHTML = regimes
    .map(
      (r) =>
        `<option value="${escapeHtml(r.key)}">${escapeHtml(r.label_id)} (SELL &gt;= +${escapeHtml(
          r.bearish_threshold
        )} | BUY &lt;= -${escapeHtml(r.bullish_threshold)})</option>`
    )
    .join("");

  // Gunakan THIN_LIQUIDITY secara otomatis jika Bank Holiday terdeteksi
  if (state.health?.thin_liquidity_detected) {
    selRegime.value = "THIN_LIQUIDITY";
  } else if (state.health?.default_regime) {
    selRegime.value = state.health.default_regime;
  }

  if (state.health?.default_multiplier) {
    $("input-multiplier").value = state.health.default_multiplier;
  }

  updateRegimeHintAndGuardrail();
  renderCalculatorInputs();
}

function updateRegimeHintAndGuardrail() {
  const regimeKey = $("select-regime").value;
  const regimeSpec = findRegimeSpec(regimeKey);
  $("regime-note-preview").textContent = regimeSpec ? regimeSpec.note : "";

  const rawMult = $("input-multiplier").value.trim().replace(",", ".");
  const parsedNum = Number(rawMult);
  const isOverOne = !Number.isNaN(parsedNum) && parsedNum > 1.0;
  const isDefensive = Boolean(regimeSpec?.is_defensive);

  const warnEl = $("multiplier-guardrail-msg");
  const forceWrap = $("wrap-force-multiplier");
  if (isDefensive && isOverOne) {
    warnEl.textContent =
      "Peringatan: Pengali > 1.00x pada regime defensif akan dibatasi ke 1.00x kecuali opsi Paksa dicentang.";
    warnEl.hidden = false;
    forceWrap.hidden = false;
  } else {
    warnEl.hidden = true;
    forceWrap.hidden = true;
    $("chk-force-multiplier").checked = false;
  }
}

function getActiveBundleSpecsForForm() {
  const mode = $("calc-mode").value;
  if (mode === "single") {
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
          },
        ],
      },
    ];
  }

  const b1 = findBundleSpec($("select-bundle-1").value);
  if (mode === "simultaneous") {
    const b2 = findBundleSpec($("select-bundle-2").value);
    return [b1, b2].filter(Boolean);
  }
  return b1 ? [b1] : [];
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
        ? `Revisi Sensitif: koef ${bundle.revision_weight}, konflik keras >= ±${bundle.revision_hard_conflict_z}σ`
        : `Revisi Standar: koef ${bundle.revision_weight}`;
      const rowsHtml = bundle.components
        .map((comp) => {
          const pf = prefillMap?.[comp.indicator_key] || {};
          const ph = unitPlaceholder(comp.unit);
          const polLabel = comp.polarity > 0 ? "+ USD Kuat" : "- USD Lemah";
          const revClass = comp.is_revision_indicator ? "rev-highlight" : "";
          const revTag = comp.is_revision_indicator
            ? ` <span class="pill pill-cyan">Indikator Revisi</span>`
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
            <span class="pill pill-muted">${escapeHtml(revInfo)}</span>
          </div>
          ${rowsHtml}
        </div>
      `;
    })
    .join("");
}

function updateModeVisibility() {
  const mode = $("calc-mode").value;
  $("group-bundle-1").hidden = mode === "single";
  $("group-bundle-2").hidden = mode !== "simultaneous";
  $("group-single-indicator").hidden = mode !== "single";
  $("label-bundle-1").textContent =
    mode === "simultaneous" ? "Paket Serentak ke-1" : "Pilih Paket Berita";
  renderCalculatorInputs();
}

function collectScorePayload({ allowImplausible = false } = {}) {
  const mode = $("calc-mode").value;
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

  if (mode === "simultaneous" && bundlesPayload.length === 2) {
    if (bundlesPayload[0].bundle_key === bundlesPayload[1].bundle_key) {
      throw new Error("Pilih dua paket berita yang berbeda untuk mode Rilis Serentak [SERENTAK].");
    }
  }

  const base = {
    market_regime: $("select-regime").value,
    macro_multiplier: $("input-multiplier").value.trim() || "1.0",
    force_multiplier: $("chk-force-multiplier").checked,
    dry_run: $("chk-dry-run").checked,
    allow_implausible: allowImplausible,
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

// ============================================================================
// Evaluasi Skor & Render Dashboard Hasil
// ============================================================================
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
    showToast("Sinyal XAUUSD berhasil dihitung dengan presisi Decimal.", "success", 2800);
  } catch (err) {
    if (
      err.status === 422 &&
      err.payload?.detail?.code === "PLAUSIBILITY_CONFIRMATION_REQUIRED"
    ) {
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
  const list = $("plaus-alerts-list");
  list.innerHTML = alerts
    .map((a) => `<li>${escapeHtml(a.message)}</li>`)
    .join("");
  dialog.showModal();
}

function renderScoringOutput(data) {
  $("result-empty").hidden = true;
  $("result-content").hidden = false;

  // 1. Banner Lintas-Paket bila [SERENTAK]
  const crossPanel = $("cross-bundle-panel");
  if (data.cross_bundle) {
    crossPanel.hidden = false;
    crossPanel.className = `signal-banner tone-${data.cross_bundle.tone}`;
    const warnsHtml = (data.cross_bundle.warnings || [])
      .map((w) => `<div class="inline-alert">! ${escapeHtml(w)}</div>`)
      .join("");
    crossPanel.innerHTML = `
      <div class="signal-headline">STATUS LINTAS-PAKET [SERENTAK]: ${escapeHtml(data.cross_bundle.status)}</div>
      <p class="signal-subline">${escapeHtml(
        data.cross_bundle.conflict_summary ||
          "Kedua paket serentak telah dievaluasi dalam satu sesi rilis."
      )}</p>
      ${warnsHtml ? `<div class="inline-alerts">${warnsHtml}</div>` : ""}
    `;
  } else {
    crossPanel.hidden = true;
    crossPanel.innerHTML = "";
  }

  // 2. Kartu Hasil Per Paket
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
            <p class="field-hint" style="margin-top:0.3rem;color:var(--text-secondary);">
              Regime: ${escapeHtml(res.market_regime_label)}
              (SELL &gt;= +${escapeHtml(res.regime_bearish_threshold)} | BUY &lt;= -${escapeHtml(res.regime_bullish_threshold)})
              &bull; ${escapeHtml(res.timestamp_wib)}
            </p>
          </div>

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

  // 3. Render Checklist 4-Poin Interaktif
  renderInteractiveChecklist(data.checklist || state.metadata?.checklist || []);

  // 4. Tombol Simpan Jurnal mengikuti dry_run
  const saveBtn = $("btn-save-journal");
  saveBtn.disabled = Boolean(data.dry_run);
  saveBtn.textContent = data.dry_run
    ? "Simpan Jurnal Diblokir (Dry-Run)"
    : "Simpan ke Jurnal Kalibrasi";
}

function renderInteractiveChecklist(items) {
  const container = $("checklist-items");
  const cleanLabels = items.map((line) => line.replace(/^\[[ xX]\]\s*/, ""));
  container.innerHTML = cleanLabels
    .map(
      (label, i) => `
      <label class="check-item" id="chk-wrap-${i}">
        <input type="checkbox" class="pre-exec-check" data-check-idx="${i}">
        <span>${escapeHtml(label)}</span>
      </label>
    `
    )
    .join("");

  const updateProgress = () => {
    const all = Array.from(container.querySelectorAll(".pre-exec-check"));
    const done = all.filter((c) => c.checked).length;
    const pill = $("checklist-progress");
    pill.textContent = `${done} / ${all.length} Selesai`;
    pill.className = done === all.length && all.length > 0 ? "pill pill-green" : "pill pill-muted";
    all.forEach((c) => {
      c.closest(".check-item")?.classList.toggle("checked", c.checked);
    });
  };

  container.querySelectorAll(".pre-exec-check").forEach((box) => {
    box.addEventListener("change", updateProgress);
  });
  updateProgress();
}

// ============================================================================
// Pengiriman Telegram + PIN Modal
// ============================================================================
function requestTelegramSend(mode = "score") {
  const dryRun = $("chk-dry-run").checked;
  if (dryRun) {
    showToast("Mode Latihan (Dry-Run) aktif: pengiriman Telegram diblokir.", "warning");
    return;
  }
  if (mode === "score" && !state.lastScorePayload) {
    showToast("Hitung sinyal terlebih dahulu sebelum mengirim ke Telegram.", "warning");
    return;
  }

  state.pendingTelegramMode = mode;
  if (state.health?.pin_required) {
    const dialog = $("dialog-pin");
    $("input-access-pin").value = "";
    dialog.showModal();
  } else {
    dispatchTelegramNotification(mode, "");
  }
}

async function dispatchTelegramNotification(mode, accessPin) {
  const headers = { "Content-Type": "application/json" };
  if (accessPin) {
    headers["X-Access-Pin"] = accessPin;
  }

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
      showToast(res.message || "Terkirim ke Telegram.", "success");
    } else if (res.dry_run) {
      showToast(res.message, "warning");
    } else {
      showToast(res.error || res.message || "Telegram tidak terkirim.", "error");
    }
  } catch (err) {
    showToast(err.message, "error");
  }
}

// ============================================================================
// Tab 2: Jadwal Berita USD (XAUUSD) & Pre-Fill Otomatis
// ============================================================================
function impactBadgeHtml(category, label) {
  if (category === "QUALITATIVE_HIGH") {
    return `<span class="pill pill-purple">${escapeHtml(label)}</span>`;
  }
  if (category === "NUMERIC_BUNDLE") {
    return `<span class="pill pill-red">${escapeHtml(label)}</span>`;
  }
  if (category === "BANK_HOLIDAY") {
    return `<span class="pill pill-yellow">${escapeHtml(label)}</span>`;
  }
  if (category === "SECONDARY_MACRO") {
    return `<span class="pill pill-yellow">${escapeHtml(label)}</span>`;
  }
  return `<span class="pill pill-muted">${escapeHtml(label)}</span>`;
}

function updateThinLiquidityBanner(detected, alertText) {
  const banner = $("thin-liquidity-banner");
  if (detected && alertText) {
    $("thin-liquidity-text").textContent = alertText;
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
    updateThinLiquidityBanner(data.thin_liquidity_detected, data.thin_liquidity_alert);

    const cacheTxt = data.from_cache
      ? data.is_stale_cache
        ? "CACHE LAMA"
        : "CACHE"
      : "LIVE";
    $("usd-schedule-meta").textContent =
      `Provider: ${data.provider.toUpperCase()} (${cacheTxt})` +
      (data.fetched_at_wib ? ` • Pembaruan: ${data.fetched_at_wib}` : "");

    const warnBox = $("usd-warnings-box");
    if (data.warnings?.length) {
      warnBox.hidden = false;
      warnBox.innerHTML = data.warnings
        .map((w) => `<div class="inline-alert">! ${escapeHtml(w)}</div>`)
        .join("");
    } else {
      warnBox.hidden = true;
    }

    const concBox = $("usd-concurrent-box");
    if (data.concurrent_warnings?.length) {
      concBox.hidden = false;
      concBox.innerHTML = data.concurrent_warnings
        .map((w) => `<div class="inline-alert">! ${escapeHtml(w)}</div>`)
        .join("");
    } else {
      concBox.hidden = true;
    }

    if (!data.events.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="table-placeholder">Tidak ada jadwal berita USD relevan XAUUSD pada periode ini.</td></tr>`;
    } else {
      tbody.innerHTML = data.events
        .map((evt) => {
          const serentakBadge = evt.is_concurrent
            ? ` <span class="pill pill-yellow">[SERENTAK]</span>`
            : "";
          const enrichedNote = evt.enriched_from
            ? `<div class="comp-meta-sub">Dilengkapi dari ${escapeHtml(evt.enriched_from)}</div>`
            : "";
          const canLoad = evt.category === "NUMERIC_BUNDLE" && evt.bundle_key;
          const loadBtn = canLoad
            ? `<button type="button" class="btn btn-secondary btn-xs btn-load-event" data-bundle="${escapeHtml(
                evt.bundle_key
              )}" data-concurrent="${escapeHtml((evt.concurrent_bundles || []).join(","))}">Muat ke Kalkulator</button>`
            : `<span class="comp-meta-sub">${
                evt.category === "QUALITATIVE_HIGH" ? "Event-Risk" : "-"
              }</span>`;

          return `
            <tr>
              <th scope="row" class="mono">
                <div>${escapeHtml(evt.timestamp_wib.replace(":00 WIB", " WIB"))}</div>
                <div class="comp-meta-sub">${escapeHtml(evt.timestamp_et.replace(":00 ", " "))}</div>
              </th>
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
          loadBundleFromScheduleIntoCalculator(bKey, concurrent);
        });
      });
    }

    const notes = [];
    if (data.hidden_ignored_count > 0) {
      notes.push(
        `${data.hidden_ignored_count} berita kebisingan non-XAUUSD (Crude Oil/Gas/energi) disembunyikan. Centang "Tampilkan Semua Berita" untuk melihatnya.`
      );
    }
    notes.push(
      "Event Kualitatif (FOMC/FED) ditampilkan sebagai peringatan event-risk dan tidak dimasukkan ke rumus Z-Score numerik."
    );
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
    if (spec) {
      spec.components.forEach((c) => targetIndicators.add(c.indicator_key));
    } else if (bk.startsWith("SINGLE_RELEASE:")) {
      targetIndicators.add(bk.split(":")[1]);
    }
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
      if (!(evt.indicator_key in prefill)) {
        prefill[evt.indicator_key] = entry;
      }
    } else {
      fallbackPast[evt.indicator_key] = entry;
    }
  }

  for (const [k, v] of Object.entries(fallbackPast)) {
    if (!(k in prefill)) {
      prefill[k] = v;
    }
  }
  return prefill;
}

function loadBundleFromScheduleIntoCalculator(primaryBundleKey, concurrentBundles = []) {
  const distinct = Array.from(new Set([primaryBundleKey, ...concurrentBundles])).filter((k) =>
    Boolean(findBundleSpec(k))
  );
  if (distinct.length >= 2) {
    $("calc-mode").value = "simultaneous";
    updateModeVisibility();
    $("select-bundle-1").value = distinct[0];
    $("select-bundle-2").value = distinct[1];
  } else {
    $("calc-mode").value = "bundle";
    updateModeVisibility();
    $("select-bundle-1").value = primaryBundleKey;
  }

  const prefillMap = buildPrefillMapFromSchedule(state.usdSchedule, distinct);
  renderCalculatorInputs(prefillMap);
  activateTab("tab-calculator");
  showToast(
    distinct.length >= 2
      ? `Paket serentak (${distinct.join(" + ")}) dimuat ke Kalkulator.`
      : `Paket ${primaryBundleKey} dimuat dengan pre-fill Forecast & Previous.`,
    "success"
  );
}

async function handlePrefillFromScheduleClick() {
  const btn = $("btn-prefill-schedule");
  btn.disabled = true;
  try {
    if (!state.usdSchedule) {
      await loadUsdSchedule(false);
    }
    const specs = getActiveBundleSpecsForForm();
    const keys = specs.map((s) => s.key);
    const prefillMap = buildPrefillMapFromSchedule(state.usdSchedule, keys);
    const foundCount = Object.keys(prefillMap).length;
    renderCalculatorInputs(prefillMap);
    if (foundCount > 0) {
      showToast(`Berhasil mengisi otomatis ${foundCount} indikator dari jadwal USD.`, "success");
    } else {
      showToast(
        "Belum ada jadwal minggu ini untuk paket terpilih; silakan isi Forecast secara manual.",
        "warning"
      );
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
    if (data.warnings?.length) {
      warnBox.hidden = false;
      warnBox.innerHTML = data.warnings
        .map((w) => `<div class="inline-alert">! ${escapeHtml(w)}</div>`)
        .join("");
    } else {
      warnBox.hidden = true;
    }

    if (!data.events.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="table-placeholder">Tidak ada berita Non-USD untuk filter saat ini.</td></tr>`;
      return;
    }

    tbody.innerHTML = data.events
      .map((evt) => {
        const impClass = evt.impact_label_id === "TINGGI" ? "pill-red" : "pill-yellow";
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
function loadJournalFromStorage() {
  try {
    const raw = window.localStorage.getItem(JOURNAL_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    state.journalRows = Array.isArray(parsed) ? parsed : [];
  } catch {
    state.journalRows = [];
  }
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
  const rows = state.lastScoreResponse.journal_rows || [];
  if (!rows.length) return;

  rows.forEach((row) => {
    state.journalRows.unshift({ ...row });
  });
  persistJournalToStorage();
  renderJournalTable();
  showToast(`${rows.length} baris sinyal ditambahkan ke Jurnal Kalibrasi.`, "success");
}

function renderJournalTable() {
  $("journal-count-badge").textContent = String(state.journalRows.length);

  // Statistik Ringkas
  const bull = state.journalRows.filter((r) => String(r.Signal_Bias).includes("BULLISH")).length;
  const bear = state.journalRows.filter((r) => String(r.Signal_Bias).includes("BEARISH")).length;
  const conf = state.journalRows.filter((r) => String(r.Signal_Bias).includes("KONFLIK")).length;
  $("journal-stats").innerHTML = `
    <span class="pill pill-muted">Total: ${state.journalRows.length}</span>
    <span class="pill pill-green">Bullish: ${bull}</span>
    <span class="pill pill-red">Bearish: ${bear}</span>
    <span class="pill pill-yellow">Konflik: ${conf}</span>
  `;

  const tbody = $("journal-tbody");
  if (!state.journalRows.length) {
    tbody.innerHTML = `<tr><td colspan="10" class="table-placeholder">Belum ada catatan jurnal. Hitung sinyal lalu klik Simpan ke Jurnal Kalibrasi.</td></tr>`;
    return;
  }

  tbody.innerHTML = state.journalRows
    .map((row, idx) => {
      const bias = String(row.Signal_Bias || "");
      let sigClass = "pill-muted";
      if (bias.includes("BULLISH")) sigClass = "pill-green";
      else if (bias.includes("BEARISH")) sigClass = "pill-red";
      else if (bias.includes("KONFLIK")) sigClass = "pill-yellow";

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
          <td data-label="XAU 1m">
            <input type="text" class="journal-inline-input mono" data-j-field="XAU_Move_1m" placeholder="mis. +45p" value="${escapeHtml(row.XAU_Move_1m || "")}">
          </td>
          <td data-label="XAU 5m">
            <input type="text" class="journal-inline-input mono" data-j-field="XAU_Move_5m" placeholder="mis. +110p" value="${escapeHtml(row.XAU_Move_5m || "")}">
          </td>
          <td data-label="XAU 15m">
            <input type="text" class="journal-inline-input mono" data-j-field="XAU_Move_15m" placeholder="mis. +180p" value="${escapeHtml(row.XAU_Move_15m || "")}">
          </td>
          <td data-label="Max Spread">
            <input type="text" class="journal-inline-input mono" data-j-field="Max_Spread" placeholder="mis. 3.2" value="${escapeHtml(row.Max_Spread || "")}">
          </td>
          <td data-label="Catatan Eksekusi">
            <input type="text" class="journal-inline-input notes-input" data-j-field="Execution_Notes" placeholder="Catatan kalibrasi..." value="${escapeHtml(row.Execution_Notes || "")}">
          </td>
          <td data-label="Hapus">
            <button type="button" class="btn btn-danger-outline btn-xs btn-del-jrow" data-del-idx="${idx}" aria-label="Hapus baris jurnal ${idx + 1}">&times;</button>
          </td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll(".journal-inline-input").forEach((input) => {
    input.addEventListener("change", () => {
      const tr = input.closest("tr");
      const rowIdx = Number(tr.dataset.jIdx);
      const field = input.dataset.jField;
      if (state.journalRows[rowIdx]) {
        state.journalRows[rowIdx][field] = input.value;
        persistJournalToStorage();
      }
    });
  });

  tbody.querySelectorAll(".btn-del-jrow").forEach((btn) => {
    btn.addEventListener("click", () => {
      const idx = Number(btn.dataset.delIdx);
      state.journalRows.splice(idx, 1);
      persistJournalToStorage();
      renderJournalTable();
      showToast("Baris jurnal dihapus.", "info", 2200);
    });
  });
}

async function exportJournalCsv() {
  if (!state.journalRows.length) {
    showToast("Jurnal masih kosong; tidak ada baris untuk diekspor.", "warning");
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
    showToast("File news_journal.csv (utf-8-sig, 19 kolom) berhasil diunduh.", "success");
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
      } else if (ch === '"') {
        inQuotes = false;
      } else {
        field += ch;
      }
    } else if (ch === '"') {
      inQuotes = true;
    } else if (ch === ",") {
      row.push(field);
      field = "";
    } else if (ch === "\r" || ch === "\n") {
      if (ch === "\r" && clean[i + 1] === "\n") i += 1;
      row.push(field);
      if (row.some((cell) => cell.length > 0)) rows.push(row);
      row = [];
      field = "";
    } else {
      field += ch;
    }
  }
  if (field.length > 0 || row.length > 0) {
    row.push(field);
    if (row.some((cell) => cell.length > 0)) rows.push(row);
  }
  return rows;
}

function handleImportCsvFile(file) {
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    const matrix = parseCsvText(String(reader.result || ""));
    if (matrix.length < 2) {
      showToast("File CSV kosong atau tidak memiliki data baris.", "warning");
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
    showToast(`Berhasil mengimpor ${imported.length} baris jurnal dari CSV.`, "success");
  };
  reader.readAsText(file, "utf-8");
}

// ============================================================================
// Bootstrap Aplikasi
// ============================================================================
async function bootstrap() {
  startDualClock();
  initTabs();
  initDialogClosedByFallback();
  loadJournalFromStorage();

  // Event listeners Form Kalkulator
  $("calc-mode").addEventListener("change", updateModeVisibility);
  $("select-bundle-1").addEventListener("change", () => renderCalculatorInputs());
  $("select-bundle-2").addEventListener("change", () => renderCalculatorInputs());
  $("select-single-indicator").addEventListener("change", () => renderCalculatorInputs());
  $("select-regime").addEventListener("change", updateRegimeHintAndGuardrail);
  $("input-multiplier").addEventListener("input", updateRegimeHintAndGuardrail);

  $("score-form").addEventListener("submit", (event) => {
    event.preventDefault();
    submitScore({ allowImplausible: false });
  });
  $("btn-reset-form").addEventListener("click", () => {
    renderCalculatorInputs();
    showToast("Input kalkulator direset.", "info", 1800);
  });
  $("btn-prefill-schedule").addEventListener("click", handlePrefillFromScheduleClick);
  $("btn-save-journal").addEventListener("click", saveCurrentResultToJournal);
  $("btn-send-telegram").addEventListener("click", () => requestTelegramSend("score"));
  $("btn-test-telegram").addEventListener("click", () => requestTelegramSend("test"));

  // Banner THIN_LIQUIDITY
  $("btn-apply-thin-regime").addEventListener("click", () => {
    $("select-regime").value = "THIN_LIQUIDITY";
    updateRegimeHintAndGuardrail();
    activateTab("tab-calculator");
    showToast("Regime THIN_LIQUIDITY (batas ±0.90) diaktifkan.", "warning");
  });

  // Tab 2 & Tab 3 Controls
  $("chk-show-all-usd").addEventListener("change", () => loadUsdSchedule(false));
  $("btn-refresh-usd").addEventListener("click", () => loadUsdSchedule(true));
  $("chk-radar-medium").addEventListener("change", () => loadNonUsdRadar(false));
  $("btn-refresh-radar").addEventListener("click", () => loadNonUsdRadar(true));

  // Tab 4 Jurnal Controls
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

  // Close Listeners untuk Native <dialog> (Reset returnValue setiap close)
  const plausDialog = $("dialog-plausibility");
  plausDialog.addEventListener("close", () => {
    const choice = plausDialog.returnValue;
    plausDialog.returnValue = "";
    if (choice === "confirm") {
      submitScore({ allowImplausible: true });
    }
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
      renderJournalTable();
      showToast("Seluruh catatan jurnal berhasil dihapus.", "info");
    }
  });

  // Muat Metadata & Health secara paralel
  try {
    const [bundlesMeta, health] = await Promise.all([
      apiFetchJson("/api/bundles"),
      apiFetchJson("/api/health"),
    ]);
    state.metadata = bundlesMeta;
    state.health = health;

    const rtBadge = $("badge-runtime");
    rtBadge.textContent = health.is_vercel
      ? `Vercel v${health.version}`
      : `Lokal v${health.version}`;
    rtBadge.className = "pill pill-cyan";

    const tgBadge = $("badge-telegram");
    tgBadge.textContent = health.telegram_configured
      ? "Telegram: Aktif"
      : "Telegram: Belum Dikonfigurasi";
    tgBadge.className = health.telegram_configured ? "pill pill-green" : "pill pill-yellow";

    const pinBadge = $("badge-pin");
    pinBadge.hidden = !health.pin_required;
    if (health.pin_required) pinBadge.className = "pill pill-purple";

    updateThinLiquidityBanner(health.thin_liquidity_detected, health.thin_liquidity_alert);
    populateSelectors();
    renderRadarCurrencyPills();
  } catch (err) {
    showToast(`Gagal menginisialisasi dashboard: ${err.message}`, "error", 6000);
  }
}

document.addEventListener("DOMContentLoaded", bootstrap);
