"""Backend FastAPI Vercel Serverless & Lokal untuk Sistem Analisis Berita XAUUSD (Gold)."""

from __future__ import annotations

import hmac
import sys
from contextlib import suppress
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional, Sequence

ROOT_DIR: Path = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from fastapi import FastAPI, Header, HTTPException, Query, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from config import (
    BUNDLE_SHORT_LABELS,
    BUNDLE_TO_PILLAR,
    DEFENSIVE_REGIMES,
    INDICATORS,
    LIVE_MIN_REFRESH_INTERVAL_SECONDS,
    MACRO_PILLARS,
    NON_USD_RADAR_CURRENCIES,
    ORDERED_PILLAR_KEYS,
    PRE_EXECUTION_CHECKLIST,
    REGIME_RULES,
    RELEASE_BUNDLES,
    load_settings,
    resolve_bundle,
    validate_macro_multiplier,
)
from data_fetcher import (
    fetch_auto_leading_indicators,
    fetch_enriched_schedule,
    fetch_live_enriched_schedule,
    fetch_non_usd_radar,
    get_holiday_calendar_date,
)
from logger import (
    JOURNAL_COLUMNS,
    JournalLogger,
    build_journal_row,
    export_journal_rows_to_csv_bytes,
)
from models import (
    AppSettings,
    CalendarEvent,
    CrossBundleEvaluation,
    CrossBundleStatus,
    EventCategory,
    IndicatorReading,
    MarketRegime,
    PreReleaseBias,
    ReleaseBundleSpec,
    RunMode,
    ScoringResult,
    SignalBias,
    TriggerThresholdMap,
    UnitType,
)
from notifier import (
    TelegramNotifier,
    build_cross_bundle_telegram_html,
    build_telegram_html,
    format_morning_briefing_html,
    format_post_release_cross_bundle_html,
    format_post_release_signal_html,
    format_pre_release_alert_html,
)
from scoring_engine import (
    ScoringValidationError,
    calculate_trigger_thresholds,
    evaluate_confluence,
    evaluate_release,
    evaluate_simultaneous_bundles,
)
from utils import (
    atomic_write_json,
    check_plausibility,
    format_et,
    format_indicator_value,
    format_signed_decimal,
    format_wib,
    now_utc,
    parse_economic_value,
    quantize_decimal,
    safe_read_json,
    sanitize_secrets,
    serialize_decimal,
    to_et,
    to_wib,
)

APP_VERSION: str = "2.4.0"
LIVE_ACTIVE_PAST_SECONDS: int = -20 * 60
LIVE_ACTIVE_FUTURE_SECONDS: int = 60 * 60
LIVE_ARMED_SECONDS: int = 30 * 60
LIVE_QUALITATIVE_LOOKAHEAD_SECONDS: int = 48 * 3600
CRON_PRE_MIN_SECONDS: int = 5 * 60
CRON_PRE_MAX_SECONDS: int = 35 * 60
CRON_POST_MIN_SECONDS: int = -15 * 60
CRON_POST_MAX_SECONDS: int = 0
CRON_FORCE_REFRESH_COOLDOWN_SECONDS: int = 60
CRON_MAX_SAVED_KEYS: int = 500

ORDERED_BUNDLE_KEYS: tuple[str, ...] = (
    "CPI_BUNDLE",
    "PPI_BUNDLE",
    "PCE_BUNDLE",
    "RETAIL_SALES_BUNDLE",
    "NFP_BUNDLE",
    "GDP_QOQ_RELEASE",
    "ISM_MFG_PMI_RELEASE",
    "ISM_SERVICES_PMI_RELEASE",
    "INITIAL_JOBLESS_CLAIMS_RELEASE",
)

app = FastAPI(
    title="Sistem Analisis Berita Ekonomi XAUUSD (Gold)",
    version=APP_VERSION,
    description=(
        "Mesin skor kuantitatif Decimal presisi untuk analisis rilis berita ekonomi AS "
        "terhadap XAUUSD (Gold), jadwal terfilter FOMC/Fed, dan Radar Berita Non-USD."
    ),
)


# ==============================================================================
# Skema Pydantic Request (Input string murni -> diparse ke Decimal presisi)
# ==============================================================================
class ReadingInput(BaseModel):
    """Input angka satu indikator dalam format bebas (US/Indonesia/suffix K/M/%)."""

    actual: Optional[str | int | float] = None
    forecast: Optional[str | int | float] = None
    old_previous: Optional[str | int | float] = None
    revised_previous: Optional[str | int | float] = None


class BundleScoreInput(BaseModel):
    """Satu paket rilis beserta bacaan indikatornya."""

    bundle_key: str
    readings: dict[str, ReadingInput]
    extra_warnings: list[str] = Field(default_factory=list)


class ScoreRequest(BaseModel):
    """Permintaan evaluasi skor tunggal atau serentak [SERENTAK]."""

    bundle_key: Optional[str] = None
    readings: Optional[dict[str, ReadingInput]] = None
    bundles: Optional[list[BundleScoreInput]] = None
    market_regime: str = MarketRegime.NORMAL.value
    macro_multiplier: str = "1.0"
    force_multiplier: bool = False
    dry_run: bool = False
    allow_implausible: bool = False
    save_local_journal: bool = False
    pre_release_bias: Optional[str] = None
    extra_warnings: list[str] = Field(default_factory=list)


class ThresholdRequest(BaseModel):
    """Permintaan kalkulasi Peta Ambang Pra-Rilis (Decimal eksak)."""

    bundle_key: str
    forecasts: dict[str, Optional[str | int | float]]
    market_regime: str = MarketRegime.NORMAL.value
    macro_multiplier: str = "1.0"
    force_multiplier: bool = False


class TelegramNotifyRequest(BaseModel):
    """Permintaan pengiriman notifikasi Telegram (mode 'score' atau 'test')."""

    mode: str = "score"  # "score" | "test"
    bundle_key: Optional[str] = None
    readings: Optional[dict[str, ReadingInput]] = None
    bundles: Optional[list[BundleScoreInput]] = None
    market_regime: str = MarketRegime.NORMAL.value
    macro_multiplier: str = "1.0"
    force_multiplier: bool = False
    dry_run: bool = False
    allow_implausible: bool = True
    extra_warnings: list[str] = Field(default_factory=list)


class JournalExportRequest(BaseModel):
    """Permintaan ekspor baris jurnal 19 kolom ke CSV utf-8-sig."""

    rows: list[dict[str, Any]] = Field(default_factory=list)


class MorningBriefingRequest(BaseModel):
    """Payload opsional untuk endpoint cron briefing pagi (07:00 WIB)."""

    dry_run: bool = False
    send_if_empty: bool = False


class NewsWatcherRequest(BaseModel):
    """Payload untuk endpoint cron news-watcher (ping setiap 15 menit)."""

    already_sent_keys: list[str] = Field(default_factory=list)
    dry_run: bool = False


# ==============================================================================
# Helper Internal Serialisasi & Validasi Decimal
# ==============================================================================
def _get_settings() -> AppSettings:
    """Muat konfigurasi runtime aktif (mendukung perubahan env var & mode Vercel)."""
    return load_settings(base_dir=ROOT_DIR)


def _signal_tone(bias: SignalBias) -> str:
    """Kembalikan kode warna semantik UI untuk SignalBias."""
    if bias == SignalBias.BULLISH:
        return "green"
    if bias == SignalBias.BEARISH:
        return "red"
    if bias == SignalBias.CONFLICT:
        return "yellow"
    return "gray"


def _serialize_bundle_spec(b: ReleaseBundleSpec) -> dict[str, Any]:
    """Serialisasi satu ReleaseBundleSpec menjadi dict JSON lengkap."""
    comps = []
    for ind_key, weight in b.weights.items():
        spec = INDICATORS[ind_key]
        comps.append(
            {
                "indicator_key": spec.key,
                "display_name": spec.display_name,
                "category": spec.category,
                "unit": spec.canonical_unit.value,
                "historical_std_dev": str(spec.historical_std_dev),
                "polarity": spec.polarity,
                "plausible_min": str(spec.plausible_min),
                "plausible_max": str(spec.plausible_max),
                "weight": str(weight),
                "weight_pct": int(weight * Decimal("100")),
                "is_revision_indicator": ind_key == b.primary_revision_indicator,
                "placeholder": spec.placeholder,
            }
        )
    return {
        "key": b.key,
        "display_name": b.display_name,
        "short_label": BUNDLE_SHORT_LABELS.get(b.key, b.key),
        "pillar_key": BUNDLE_TO_PILLAR.get(b.key),
        "is_single_release": b.is_single_release,
        "primary_revision_indicator": b.primary_revision_indicator,
        "revision_weight": str(b.revision_weight),
        "revision_contribution_cap": str(b.revision_contribution_cap),
        "revision_hard_conflict_z": (
            str(b.revision_hard_conflict_z)
            if b.revision_hard_conflict_z is not None
            else None
        ),
        "components": comps,
    }


def _format_threshold_display(value: Decimal, unit: UnitType) -> str:
    """Format nilai ambang pemicu secara bersih (2 desimal untuk %/INDEX, 1 desimal untuk K)."""
    places = 1 if unit == UnitType.THOUSANDS else 2
    rounded = quantize_decimal(value, places=places)
    return format_indicator_value(rounded, unit)


def _serialize_threshold_map(tmap: TriggerThresholdMap) -> dict[str, Any]:
    """Serialisasi TriggerThresholdMap menjadi JSON presisi (Decimal eksak + label UI)."""
    fcst_disp = _format_threshold_display(tmap.anchor_forecast, tmap.anchor_unit)
    sell_disp = _format_threshold_display(tmap.sell_trigger_actual, tmap.anchor_unit)
    buy_disp = _format_threshold_display(tmap.buy_trigger_actual, tmap.anchor_unit)
    strong_sell_disp = _format_threshold_display(tmap.strong_sell_trigger_actual, tmap.anchor_unit)
    strong_buy_disp = _format_threshold_display(tmap.strong_buy_trigger_actual, tmap.anchor_unit)

    low_neutral, high_neutral = (
        (buy_disp, sell_disp) if tmap.anchor_polarity > 0 else (sell_disp, buy_disp)
    )

    return {
        "bundle_key": tmap.bundle_key,
        "bundle_name": tmap.bundle_name,
        "anchor_indicator_key": tmap.anchor_indicator_key,
        "anchor_display_name": tmap.anchor_display_name,
        "anchor_unit": tmap.anchor_unit.value,
        "anchor_polarity": tmap.anchor_polarity,
        "anchor_std_dev": str(tmap.anchor_std_dev),
        "anchor_normalized_weight": serialize_decimal(tmap.anchor_normalized_weight, places=4),
        "anchor_forecast": serialize_decimal(tmap.anchor_forecast),
        "anchor_forecast_display": fcst_disp,
        "market_regime": tmap.market_regime.value,
        "market_regime_label": tmap.market_regime.label_id,
        "bearish_threshold": str(tmap.regime_rule.bearish_threshold),
        "bullish_threshold": str(tmap.regime_rule.bullish_threshold),
        "requested_multiplier": serialize_decimal(tmap.requested_multiplier, places=2),
        "effective_multiplier": serialize_decimal(tmap.effective_multiplier, places=2),
        "sell_operator": tmap.sell_operator,
        "buy_operator": tmap.buy_operator,
        "sell_trigger_actual": serialize_decimal(tmap.sell_trigger_actual),
        "buy_trigger_actual": serialize_decimal(tmap.buy_trigger_actual),
        "strong_sell_trigger_actual": serialize_decimal(tmap.strong_sell_trigger_actual),
        "strong_buy_trigger_actual": serialize_decimal(tmap.strong_buy_trigger_actual),
        "sell_trigger_display": sell_disp,
        "buy_trigger_display": buy_disp,
        "strong_sell_trigger_display": strong_sell_disp,
        "strong_buy_trigger_display": strong_buy_disp,
        "sell_label": f"Aktual {tmap.sell_operator} {sell_disp}",
        "buy_label": f"Aktual {tmap.buy_operator} {buy_disp}",
        "strong_sell_label": f"Kuat {tmap.sell_operator} {strong_sell_disp}",
        "strong_buy_label": f"Kuat {tmap.buy_operator} {strong_buy_disp}",
        "neutral_range_label": f"{low_neutral} s/d {high_neutral}",
        "sell_delta": serialize_decimal(tmap.sell_delta),
        "buy_delta": serialize_decimal(tmap.buy_delta),
        "is_multi_component": tmap.is_multi_component,
        "footnote": tmap.footnote,
        "warnings": list(tmap.warnings),
    }


def _parse_pre_release_bias(raw: Optional[str]) -> PreReleaseBias:
    """Parse bias pra-rilis opsional ('HAWKISH' | 'DOVISH' | 'MIXED' | 'UNSET')."""
    if not raw or not raw.strip():
        return PreReleaseBias.UNSET
    cleaned = raw.strip().upper()
    if cleaned in ("HAWKISH", "PANAS", "BEARISH_XAU", PreReleaseBias.HAWKISH.value.upper()):
        return PreReleaseBias.HAWKISH
    if cleaned in ("DOVISH", "DINGIN", "BULLISH_XAU", PreReleaseBias.DOVISH.value.upper()):
        return PreReleaseBias.DOVISH
    if cleaned in ("MIXED", "NETRAL", "NEUTRAL", PreReleaseBias.MIXED.value.upper()):
        return PreReleaseBias.MIXED
    return PreReleaseBias.UNSET


def _serialize_scoring_result(
    result: ScoringResult,
    *,
    dry_run: bool,
    pre_release_bias: PreReleaseBias = PreReleaseBias.UNSET,
) -> dict[str, Any]:
    """Serialisasi ScoringResult menjadi JSON presisi (seluruh Decimal berupa string eksak)."""
    components_out: list[dict[str, Any]] = []
    for comp in result.components:
        components_out.append(
            {
                "indicator_key": comp.indicator_key,
                "display_name": comp.display_name,
                "unit": comp.unit.value,
                "polarity": comp.polarity,
                "historical_std_dev": str(comp.historical_std_dev),
                "is_active": comp.is_active,
                "actual": serialize_decimal(comp.actual),
                "actual_display": format_indicator_value(comp.actual, comp.unit)
                if comp.is_active
                else "LEWATI",
                "forecast": serialize_decimal(comp.forecast),
                "forecast_display": format_indicator_value(comp.forecast, comp.unit),
                "old_previous": serialize_decimal(comp.old_previous),
                "old_previous_display": format_indicator_value(comp.old_previous, comp.unit),
                "revised_previous": serialize_decimal(comp.revised_previous),
                "revised_previous_display": format_indicator_value(
                    comp.revised_previous, comp.unit
                ),
                "raw_weight": serialize_decimal(comp.raw_weight, places=4),
                "normalized_weight": serialize_decimal(comp.normalized_weight, places=4),
                "weight_pct": str(quantize_decimal(comp.normalized_weight * Decimal("100"), 1)),
                "unclipped_z_score": serialize_decimal(comp.unclipped_z_score, places=4),
                "z_score": serialize_decimal(comp.z_score, places=4),
                "z_score_signed": (
                    format_signed_decimal(comp.z_score) if comp.z_score is not None else None
                ),
                "was_capped": comp.was_capped,
            }
        )

    confluence = evaluate_confluence(result.signal_bias, pre_release_bias)
    exec_notes = (
        confluence.journal_prefix
        if pre_release_bias != PreReleaseBias.UNSET
        else ""
    )

    return {
        "bundle_key": result.bundle_key,
        "bundle_name": result.bundle_name,
        "pillar_key": BUNDLE_TO_PILLAR.get(result.bundle_key),
        "run_mode": result.run_mode.value,
        "run_mode_label": result.run_mode.label_id,
        "market_regime": result.market_regime.value,
        "market_regime_label": result.market_regime.label_id,
        "regime_bearish_threshold": str(result.regime_rule.bearish_threshold),
        "regime_bullish_threshold": str(result.regime_rule.bullish_threshold),
        "regime_note": result.regime_rule.note,
        "macro_multiplier": serialize_decimal(result.macro_multiplier, places=2),
        "timestamp_utc": result.timestamp_utc.isoformat(),
        "timestamp_et": result.timestamp_et,
        "timestamp_wib": result.timestamp_wib,
        "components": components_out,
        "revision_indicator": result.revision_indicator,
        "revision_indicator_name": (
            INDICATORS[result.revision_indicator].display_name
            if result.revision_indicator and result.revision_indicator in INDICATORS
            else None
        ),
        "revision_z_score": serialize_decimal(result.revision_z_score, places=4),
        "revision_z_score_signed": (
            format_signed_decimal(result.revision_z_score)
            if result.revision_z_score is not None
            else None
        ),
        "revision_was_capped": result.revision_was_capped,
        "primary_composite": serialize_decimal(result.primary_composite, places=4),
        "primary_composite_signed": format_signed_decimal(result.primary_composite),
        "revision_contribution": serialize_decimal(result.revision_contribution, places=4),
        "revision_contribution_signed": format_signed_decimal(result.revision_contribution),
        "raw_composite": serialize_decimal(result.raw_composite, places=4),
        "raw_composite_signed": format_signed_decimal(result.raw_composite),
        "final_composite": serialize_decimal(result.final_composite, places=4),
        "final_composite_signed": format_signed_decimal(result.final_composite),
        "magnitude": result.magnitude.value,
        "magnitude_label": result.magnitude.label_id,
        "signal_bias": result.signal_bias.value,
        "signal_key": result.signal_bias.name,
        "signal_tone": _signal_tone(result.signal_bias),
        "has_hard_conflict": result.has_hard_conflict,
        "conflict_reasons": list(result.conflict_reasons),
        "warnings": list(result.warnings),
        "normalization_notes": list(result.normalization_notes),
        "confluence": {
            "tag": confluence.tag.value,
            "tag_key": confluence.tag.name,
            "pre_release_bias": confluence.pre_release_bias.value,
            "message": confluence.message,
            "journal_prefix": confluence.journal_prefix,
        },
        "checklist": list(PRE_EXECUTION_CHECKLIST),
        "telegram_html": build_telegram_html(result, dry_run=dry_run),
        "journal_row": build_journal_row(result, execution_notes=exec_notes),
    }


def _serialize_cross_bundle(
    evaluation: CrossBundleEvaluation,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    """Serialisasi hasil evaluasi konflik lintas-paket [SERENTAK]."""
    if evaluation.status == CrossBundleStatus.CROSS_CONFLICT:
        tone = "yellow"
    elif evaluation.status in (CrossBundleStatus.ALIGNED, CrossBundleStatus.SINGLE_DOMINANT):
        valid_bias = next(
            (
                r.signal_bias
                for r in evaluation.results
                if r.signal_bias in (SignalBias.BULLISH, SignalBias.BEARISH)
            ),
            SignalBias.NO_TRADE,
        )
        tone = _signal_tone(valid_bias)
    else:
        tone = "gray"

    return {
        "has_cross_conflict": evaluation.has_cross_conflict,
        "status": evaluation.status.value,
        "status_key": evaluation.status.name,
        "tone": tone,
        "conflict_summary": evaluation.conflict_summary,
        "warnings": list(evaluation.warnings),
        "telegram_html": build_cross_bundle_telegram_html(evaluation, dry_run=dry_run),
    }


def _normalize_bundle_inputs(
    bundle_key: Optional[str],
    readings: Optional[dict[str, ReadingInput]],
    bundles: Optional[list[BundleScoreInput]],
    extra_warnings: list[str],
) -> list[BundleScoreInput]:
    """Normalkan payload tunggal atau multi-paket menjadi daftar BundleScoreInput."""
    if bundles is not None and len(bundles) > 0:
        return bundles
    if bundle_key is not None and readings is not None:
        return [
            BundleScoreInput(
                bundle_key=bundle_key,
                readings=readings,
                extra_warnings=extra_warnings,
            )
        ]
    raise HTTPException(
        status_code=400,
        detail="Payload wajib menyertakan 'bundle_key' + 'readings' atau daftar 'bundles'.",
    )


def _parse_and_score_bundles(
    bundle_inputs: list[BundleScoreInput],
    *,
    market_regime_raw: str,
    macro_multiplier_raw: str,
    force_multiplier: bool,
    allow_implausible: bool,
) -> tuple[MarketRegime, Decimal, list[ScoringResult], Optional[CrossBundleEvaluation]]:
    """Parse seluruh input string menjadi Decimal murni, cek batas wajar, lalu jalankan engine."""
    try:
        regime = MarketRegime(market_regime_raw.strip().upper())
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Regime pasar tidak dikenal: '{market_regime_raw}'.",
        ) from exc

    try:
        multiplier, _ = validate_macro_multiplier(macro_multiplier_raw, clamp=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    resolved_items: list[tuple[ReleaseBundleSpec, dict[str, IndicatorReading], list[str]]] = []
    plausibility_alerts: list[dict[str, str]] = []

    for item in bundle_inputs:
        try:
            bundle = resolve_bundle(item.bundle_key)
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        parsed_readings: dict[str, IndicatorReading] = {}
        for raw_ind_key, r_in in item.readings.items():
            ind_key = raw_ind_key.strip().upper()
            if ind_key not in bundle.weights:
                raise HTTPException(
                    status_code=400,
                    detail=f"Indikator '{ind_key}' bukan bagian dari paket '{bundle.key}'.",
                )
            spec = INDICATORS[ind_key]
            notes: list[str] = []

            def _parse_field(raw_val: Any, field_label: str) -> Optional[Decimal]:
                if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
                    return None
                try:
                    parsed = parse_economic_value(raw_val, spec.canonical_unit)
                except ValueError as err:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Format salah pada {field_label} {spec.display_name}: {err}",
                    ) from err
                if parsed is None:
                    return None
                if parsed.normalization_note is not None:
                    notes.append(f"{field_label} {spec.display_name}: {parsed.normalization_note}")
                plaus = check_plausibility(ind_key, parsed.value)
                if not plaus.is_plausible and plaus.message:
                    plausibility_alerts.append(
                        {
                            "bundle_key": bundle.key,
                            "indicator_key": ind_key,
                            "field": field_label,
                            "message": plaus.message,
                        }
                    )
                return parsed.value

            actual_val = _parse_field(r_in.actual, "Aktual")
            forecast_val = _parse_field(r_in.forecast, "Forecast")
            old_prev_val = _parse_field(r_in.old_previous, "Previous Lama")
            rev_prev_val = _parse_field(r_in.revised_previous, "Revisi Previous")
            if rev_prev_val is None and old_prev_val is not None:
                rev_prev_val = old_prev_val

            parsed_readings[ind_key] = IndicatorReading(
                indicator_key=ind_key,
                actual=actual_val,
                forecast=forecast_val,
                old_previous=old_prev_val,
                revised_previous=rev_prev_val,
                normalization_notes=tuple(notes),
            )

        resolved_items.append((bundle, parsed_readings, list(item.extra_warnings)))

    if plausibility_alerts and not allow_implausible:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "PLAUSIBILITY_CONFIRMATION_REQUIRED",
                "message": (
                    "Terdeteksi nilai di luar batas wajar indikator (pengaman typo). "
                    "Periksa kembali angka Anda atau konfirmasi untuk tetap menghitung."
                ),
                "alerts": plausibility_alerts,
            },
        )

    scored_results: list[ScoringResult] = []
    for bundle, parsed_readings, extra_warns in resolved_items:
        bundle_plaus_warns = [
            a["message"] for a in plausibility_alerts if a["bundle_key"] == bundle.key
        ]
        try:
            scored = evaluate_release(
                bundle,
                parsed_readings,
                market_regime=regime,
                macro_multiplier=multiplier,
                force_multiplier=force_multiplier,
                run_mode=RunMode.MANUAL_CLI,
                extra_warnings=tuple(extra_warns + bundle_plaus_warns),
            )
        except ScoringValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        scored_results.append(scored)

    cross_eval: Optional[CrossBundleEvaluation] = None
    if len(scored_results) >= 2:
        cross_eval = evaluate_simultaneous_bundles(scored_results)

    return regime, multiplier, scored_results, cross_eval


# ==============================================================================
# Endpoint REST API
# ==============================================================================
def _serialize_detected_holidays(
    holidays: Sequence[CalendarEvent],
    reference_utc: datetime,
) -> list[dict[str, Any]]:
    """Serialisasi Bank Holiday pemicu THIN_LIQUIDITY beserta horizon H / H+1 / H+2."""
    today_et = to_et(reference_utc).date()
    today_wib = to_wib(reference_utc).date()
    out: list[dict[str, Any]] = []
    for h in holidays:
        evt_date = get_holiday_calendar_date(h)
        d_et = (evt_date - today_et).days
        d_wib = (evt_date - today_wib).days
        diff = d_wib if abs(d_wib) <= abs(d_et) else d_et
        horizon = "H" if diff <= 0 else f"H+{diff}"
        out.append(
            {
                "country": h.country,
                "title": h.title,
                "date_et": evt_date.isoformat(),
                "timestamp_wib": "Sepanjang Hari (All Day)",
                "timestamp_et": "Sepanjang Hari (All Day)",
                "horizon_label": horizon,
            }
        )
    return out


def _health_holiday_fields(
    settings: AppSettings,
    check_schedule: bool,
    ts: datetime,
) -> tuple[bool, Optional[str], int, list[dict[str, Any]]]:
    """Ambil ringkasan Bank Holiday & THIN_LIQUIDITY untuk /api/health."""
    if not check_schedule:
        return False, None, 0, []
    try:
        sched = fetch_enriched_schedule(settings, force_refresh=False, reference_utc=ts)
        return (
            sched.thin_liquidity_detected,
            sched.thin_liquidity_alert,
            len(sched.bank_holidays),
            _serialize_detected_holidays(sched.detected_holidays, ts),
        )
    except Exception:
        return False, None, 0, []


@app.get("/api/health")
def api_health(check_schedule: bool = Query(default=True)) -> dict[str, Any]:
    """Status sistem, versi aktif, waktu server (WIB & ET), dan status Bank Holiday."""
    settings = _get_settings()
    ts = now_utc()
    thin_detected, thin_alert, holiday_count, detected_holidays = _health_holiday_fields(
        settings, check_schedule, ts
    )

    tg_token_ok = bool(
        settings.telegram_bot_token
        and "REPLACE_WITH_YOUR_BOTFATHER_TOKEN" not in settings.telegram_bot_token
    )
    tg_chat_ok = bool(settings.telegram_chat_id)
    tg_configured = bool(settings.telegram_enabled and tg_token_ok and tg_chat_ok)

    return {
        "status": "ok",
        "app_name": "Sistem Analisis Berita Ekonomi XAUUSD (Gold)",
        "version": APP_VERSION,
        "server_time_utc": ts.isoformat(),
        "server_time_wib": format_wib(ts),
        "server_time_et": format_et(ts),
        "is_vercel": settings.is_vercel,
        "web_app_url": settings.web_app_url,
        "calendar_provider": settings.calendar_provider.value,
        "pin_required": bool(settings.app_access_pin),
        "cron_configured": bool(settings.cron_secret),
        "telegram_enabled": settings.telegram_enabled,
        "telegram_configured": tg_configured,
        "telegram_env_status": {
            "TELEGRAM_BOT_TOKEN": tg_token_ok,
            "TELEGRAM_CHAT_ID": tg_chat_ok,
            "TELEGRAM_ENABLED": settings.telegram_enabled,
            "APP_ACCESS_PIN": bool(settings.app_access_pin),
            "CRON_SECRET": bool(settings.cron_secret),
        },
        "default_regime": settings.market_regime.value,
        "default_multiplier": serialize_decimal(settings.macro_multiplier, places=2),
        "thin_liquidity_detected": thin_detected,
        "thin_liquidity_alert": thin_alert,
        "detected_holidays": detected_holidays,
        "bank_holidays_count": holiday_count,
    }


@app.get("/api/bundles")
def api_bundles() -> dict[str, Any]:
    """Metadata lengkap 9 paket resmi, 19 indikator (termasuk PCE YoY), dan 5 regime."""
    bundles_out = [_serialize_bundle_spec(RELEASE_BUNDLES[b_key]) for b_key in ORDERED_BUNDLE_KEYS]

    indicators_out = [
        {
            "key": spec.key,
            "display_name": spec.display_name,
            "category": spec.category,
            "unit": spec.canonical_unit.value,
            "historical_std_dev": str(spec.historical_std_dev),
            "polarity": spec.polarity,
            "plausible_min": str(spec.plausible_min),
            "plausible_max": str(spec.plausible_max),
            "placeholder": spec.placeholder,
        }
        for spec in INDICATORS.values()
    ]

    regimes_out = [
        {
            "key": reg.value,
            "label_id": reg.label_id,
            "bearish_threshold": str(REGIME_RULES[reg].bearish_threshold),
            "bullish_threshold": str(REGIME_RULES[reg].bullish_threshold),
            "note": REGIME_RULES[reg].note,
            "is_defensive": reg in DEFENSIVE_REGIMES,
        }
        for reg in MarketRegime
    ]

    radar_currencies_out = [
        {
            "currency": spec.currency,
            "affected_pairs": list(spec.affected_pairs),
            "xauusd_indirect_effect": spec.xauusd_indirect_effect,
        }
        for spec in NON_USD_RADAR_CURRENCIES.values()
    ]

    return {
        "bundles": bundles_out,
        "indicators": indicators_out,
        "regimes": regimes_out,
        "checklist": list(PRE_EXECUTION_CHECKLIST),
        "non_usd_currencies": radar_currencies_out,
        "journal_columns": list(JOURNAL_COLUMNS),
        "bundle_to_pillar": dict(BUNDLE_TO_PILLAR),
    }


@app.get("/api/pillars")
def api_pillars() -> dict[str, Any]:
    """Metadata 4 Pilar Makro Workstation beserta indikator pendukung pra-rilis & paket resmi."""
    pillars_out: list[dict[str, Any]] = []
    for p_key in ORDERED_PILLAR_KEYS:
        pillar = MACRO_PILLARS[p_key]
        pillars_out.append(
            {
                "key": pillar.key,
                "title": pillar.title,
                "short_title": pillar.short_title,
                "subtitle": pillar.subtitle,
                "accent_color": pillar.accent_color,
                "bundle_keys": list(pillar.bundle_keys),
                "bundles": [
                    _serialize_bundle_spec(RELEASE_BUNDLES[bk]) for bk in pillar.bundle_keys
                ],
                "leading_indicators": [
                    {
                        "key": li.key,
                        "name": li.name,
                        "description": li.description,
                        "external_url": li.external_url,
                        "external_label": li.external_label,
                        "auto_source": li.auto_source,
                    }
                    for li in pillar.leading_indicators
                ],
            }
        )

    return {
        "pillars": pillars_out,
        "bundle_to_pillar": dict(BUNDLE_TO_PILLAR),
    }


@app.post("/api/thresholds")
def api_thresholds(payload: ThresholdRequest) -> dict[str, Any]:
    """Hitung Peta Ambang Pra-Rilis (Decimal eksak) untuk BUY / ZONA NETRAL / SELL."""
    try:
        bundle = resolve_bundle(payload.bundle_key)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        regime = MarketRegime(payload.market_regime.strip().upper())
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Regime pasar tidak dikenal: '{payload.market_regime}'.",
        ) from exc

    try:
        multiplier, _ = validate_macro_multiplier(payload.macro_multiplier, clamp=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    parsed_forecasts: dict[str, Optional[Decimal]] = {}
    for raw_key, raw_val in payload.forecasts.items():
        ind_key = raw_key.strip().upper()
        if ind_key not in bundle.weights:
            raise HTTPException(
                status_code=400,
                detail=f"Indikator '{ind_key}' bukan bagian dari paket '{bundle.key}'.",
            )
        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            parsed_forecasts[ind_key] = None
            continue
        spec = INDICATORS[ind_key]
        try:
            parsed = parse_economic_value(raw_val, spec.canonical_unit)
        except ValueError as err:
            raise HTTPException(
                status_code=400,
                detail=f"Format Forecast salah pada {spec.display_name}: {err}",
            ) from err
        parsed_forecasts[ind_key] = parsed.value if parsed is not None else None

    try:
        tmap = calculate_trigger_thresholds(
            bundle,
            parsed_forecasts,
            regime=regime,
            multiplier=multiplier,
            force_multiplier=payload.force_multiplier,
        )
    except ScoringValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return _serialize_threshold_map(tmap)


@app.get("/api/schedule/usd")
def api_schedule_usd(
    show_all: bool = Query(default=False),
    force_refresh: bool = Query(default=False),
) -> dict[str, Any]:
    """Jadwal berita USD terfilter XAUUSD (Tier-1 + FOMC/Fed Kualitatif + [SERENTAK] + Libur Bank)."""
    settings = _get_settings()
    schedule = fetch_enriched_schedule(settings, force_refresh=force_refresh)

    events_out: list[dict[str, Any]] = []
    hidden_ignored_count = 0
    concurrent_warnings: list[str] = []
    adp_hint: Optional[dict[str, str]] = None

    for group in schedule.groups:
        if group.is_concurrent_high_impact and group.concurrency_warning:
            concurrent_warnings.append(group.concurrency_warning)

        official_bundles_in_slot = [
            b for b in group.distinct_bundles if b in RELEASE_BUNDLES
        ]

        for evt in group.events:
            low_title = evt.title.lower()
            if "adp" in low_title and ("employment" in low_title or "non-farm" in low_title or "nonfarm" in low_title):
                adp_hint = {
                    "title": evt.title,
                    "timestamp_wib": evt.timestamp_wib,
                    "actual_raw": evt.actual_raw or "-",
                    "forecast_raw": evt.forecast_raw or "-",
                    "previous_raw": evt.previous_raw or "-",
                }

            if not show_all and evt.category == EventCategory.IGNORED:
                hidden_ignored_count += 1
                continue

            is_concurrent = group.is_concurrent_high_impact and evt.category in (
                EventCategory.NUMERIC_BUNDLE,
                EventCategory.QUALITATIVE_HIGH,
            )
            events_out.append(
                {
                    "event_id": evt.event_id,
                    "title": evt.title,
                    "country": evt.country,
                    "impact": evt.impact,
                    "category": evt.category.value,
                    "xau_impact_label": evt.xau_impact_label,
                    "bundle_key": evt.bundle_key,
                    "bundle_short_label": BUNDLE_SHORT_LABELS.get(evt.bundle_key or "", "-"),
                    "pillar_key": BUNDLE_TO_PILLAR.get(evt.bundle_key or ""),
                    "indicator_key": evt.indicator_key,
                    "timestamp_utc": evt.timestamp_utc.isoformat(),
                    "timestamp_wib": evt.timestamp_wib,
                    "timestamp_et": evt.timestamp_et,
                    "is_all_day": evt.category == EventCategory.BANK_HOLIDAY,
                    "forecast_raw": evt.forecast_raw or "-",
                    "previous_raw": evt.previous_raw or "-",
                    "actual_raw": evt.actual_raw or "-",
                    "forecast": serialize_decimal(evt.forecast),
                    "previous": serialize_decimal(evt.previous),
                    "actual": serialize_decimal(evt.actual),
                    "revised_previous": serialize_decimal(evt.revised_previous),
                    "enriched_from": evt.enriched_from,
                    "is_concurrent": is_concurrent,
                    "concurrent_bundles": official_bundles_in_slot if is_concurrent else [],
                }
            )

    holidays_out = [
        {
            "country": h.country,
            "title": h.title,
            "date_et": get_holiday_calendar_date(h).isoformat(),
            "timestamp_wib": h.timestamp_wib,
            "timestamp_et": h.timestamp_et,
        }
        for h in schedule.bank_holidays
    ]

    return {
        "provider": schedule.provider,
        "from_cache": schedule.from_cache,
        "is_stale_cache": schedule.is_stale_cache,
        "fetched_at_wib": format_wib(schedule.fetched_at_utc) if schedule.fetched_at_utc else None,
        "fetched_at_et": format_et(schedule.fetched_at_utc) if schedule.fetched_at_utc else None,
        "show_all": show_all,
        "hidden_ignored_count": hidden_ignored_count,
        "thin_liquidity_detected": schedule.thin_liquidity_detected,
        "thin_liquidity_alert": schedule.thin_liquidity_alert,
        "detected_holidays": _serialize_detected_holidays(schedule.detected_holidays, now_utc()),
        "bank_holidays": holidays_out,
        "concurrent_warnings": concurrent_warnings,
        "warnings": list(schedule.warnings),
        "adp_hint": adp_hint,
        "events": events_out,
    }


@app.get("/api/schedule/radar")
def api_schedule_radar(
    include_medium: bool = Query(default=False),
    currency: str = Query(default="ALL"),
    force_refresh: bool = Query(default=False),
) -> dict[str, Any]:
    """Radar Berita Non-USD (Read-Only Volatility Awareness — EUR/GBP/JPY/CNY/AUD/CAD/CHF)."""
    target_currency = currency.strip().upper()
    if target_currency != "ALL" and target_currency not in NON_USD_RADAR_CURRENCIES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Mata uang '{currency}' tidak didukung pada Radar Non-USD. "
                f"Pilih ALL atau salah satu: {', '.join(NON_USD_RADAR_CURRENCIES.keys())}."
            ),
        )

    settings = _get_settings()
    radar = fetch_non_usd_radar(
        settings,
        include_medium=include_medium,
        currency=target_currency,
        force_refresh=force_refresh,
    )

    events_out = [
        {
            "event_id": evt.event_id,
            "currency": evt.currency,
            "title": evt.title,
            "impact": evt.impact,
            "impact_label_id": evt.impact_label_id,
            "timestamp_utc": evt.timestamp_utc.isoformat(),
            "timestamp_wib": evt.timestamp_wib,
            "timestamp_et": evt.timestamp_et,
            "forecast_raw": evt.forecast_raw or "-",
            "previous_raw": evt.previous_raw or "-",
            "actual_raw": evt.actual_raw or "-",
            "affected_pairs": list(evt.affected_pairs),
            "xauusd_indirect_effect": evt.xauusd_indirect_effect,
        }
        for evt in radar.events
    ]

    return {
        "provider": radar.provider,
        "from_cache": radar.from_cache,
        "is_stale_cache": radar.is_stale_cache,
        "fetched_at_wib": format_wib(radar.fetched_at_utc) if radar.fetched_at_utc else None,
        "include_medium": include_medium,
        "currency": target_currency,
        "read_only_notice": (
            "Radar Berita Non-USD hanya untuk pemantauan volatilitas (read-only). "
            "Mesin Z-Score hanya digunakan untuk data ekonomi AS -> XAUUSD."
        ),
        "currencies": {
            curr: {
                "affected_pairs": list(spec.affected_pairs),
                "xauusd_indirect_effect": spec.xauusd_indirect_effect,
            }
            for curr, spec in NON_USD_RADAR_CURRENCIES.items()
        },
        "warnings": list(radar.warnings),
        "events": events_out,
    }


@app.post("/api/score")
def api_score(payload: ScoreRequest) -> dict[str, Any]:
    """Jalankan mesin Z-Score Decimal presisi (tunggal, indikator bebas, atau [SERENTAK])."""
    settings = _get_settings()
    bundle_inputs = _normalize_bundle_inputs(
        payload.bundle_key,
        payload.readings,
        payload.bundles,
        payload.extra_warnings,
    )

    regime, requested_mult, scored_results, cross_eval = _parse_and_score_bundles(
        bundle_inputs,
        market_regime_raw=payload.market_regime,
        macro_multiplier_raw=payload.macro_multiplier,
        force_multiplier=payload.force_multiplier,
        allow_implausible=payload.allow_implausible,
    )

    local_journal_saved = False
    if payload.save_local_journal and not payload.dry_run and not settings.is_vercel:
        journal = JournalLogger(settings.journal_path)
        for res in scored_results:
            write_res = journal.log_result(res, dry_run=False)
            if write_res.written:
                local_journal_saved = True

    pre_bias = _parse_pre_release_bias(payload.pre_release_bias)
    serialized_results = [
        _serialize_scoring_result(res, dry_run=payload.dry_run, pre_release_bias=pre_bias)
        for res in scored_results
    ]
    serialized_cross = (
        _serialize_cross_bundle(cross_eval, dry_run=payload.dry_run)
        if cross_eval is not None
        else None
    )

    return {
        "dry_run": payload.dry_run,
        "market_regime": regime.value,
        "market_regime_label": regime.label_id,
        "macro_multiplier_requested": serialize_decimal(requested_mult, places=2),
        "macro_multiplier_effective": serialize_decimal(
            scored_results[0].macro_multiplier, places=2
        ),
        "is_simultaneous": len(scored_results) >= 2,
        "primary_result": serialized_results[0],
        "results": serialized_results,
        "cross_bundle": serialized_cross,
        "journal_rows": [item["journal_row"] for item in serialized_results],
        "checklist": list(PRE_EXECUTION_CHECKLIST),
        "local_journal_saved": local_journal_saved,
    }


@app.post("/api/notify/telegram")
def api_notify_telegram(
    payload: TelegramNotifyRequest,
    x_access_pin: Optional[str] = Header(default=None, alias="X-Access-Pin"),
) -> dict[str, Any]:
    """Kirim sinyal HTML ke Telegram (terproteksi PIN opsional APP_ACCESS_PIN & blokir dry_run)."""
    settings = _get_settings()

    if settings.app_access_pin:
        provided = (x_access_pin or "").strip()
        if not provided or not hmac.compare_digest(provided, settings.app_access_pin):
            raise HTTPException(
                status_code=401,
                detail="PIN akses salah atau belum diisi. Masukkan PIN Telegram yang valid.",
            )

    notifier = TelegramNotifier.from_settings(settings)
    mode = payload.mode.strip().lower()

    if mode == "test":
        tg_res = notifier.send_test_message(dry_run=payload.dry_run)
        return {
            "sent": tg_res.sent,
            "dry_run": tg_res.dry_run,
            "status_code": tg_res.status_code,
            "attempts": tg_res.attempts,
            "message": (
                "Mode Latihan (Dry-Run) aktif: pengiriman pesan tes Telegram diblokir."
                if tg_res.dry_run
                else (
                    "Pesan tes berhasil terkirim ke Telegram."
                    if tg_res.sent
                    else sanitize_secrets(
                        tg_res.error or "Gagal mengirim pesan tes Telegram.",
                        settings.secret_values(),
                    )
                )
            ),
            "error": (
                sanitize_secrets(tg_res.error, settings.secret_values())
                if tg_res.error
                else None
            ),
            "message_preview": tg_res.message_preview,
        }

    bundle_inputs = _normalize_bundle_inputs(
        payload.bundle_key,
        payload.readings,
        payload.bundles,
        payload.extra_warnings,
    )
    _, _, scored_results, cross_eval = _parse_and_score_bundles(
        bundle_inputs,
        market_regime_raw=payload.market_regime,
        macro_multiplier_raw=payload.macro_multiplier,
        force_multiplier=payload.force_multiplier,
        allow_implausible=payload.allow_implausible,
    )

    if cross_eval is not None:
        tg_res = notifier.send_cross_bundle_alert(cross_eval, dry_run=payload.dry_run)
    else:
        tg_res = notifier.send_scoring_alert(scored_results[0], dry_run=payload.dry_run)

    return {
        "sent": tg_res.sent,
        "dry_run": tg_res.dry_run,
        "status_code": tg_res.status_code,
        "attempts": tg_res.attempts,
        "message": (
            "Mode Latihan (Dry-Run) aktif: pengiriman sinyal Telegram diblokir."
            if tg_res.dry_run
            else (
                "Sinyal analisis XAUUSD berhasil terkirim ke Telegram."
                if tg_res.sent
                else sanitize_secrets(
                    tg_res.error or "Gagal mengirim sinyal ke Telegram.",
                    settings.secret_values(),
                )
            )
        ),
        "error": (
            sanitize_secrets(tg_res.error, settings.secret_values())
            if tg_res.error
            else None
        ),
        "message_preview": tg_res.message_preview,
    }


@app.post("/api/journal/export-csv")
def api_journal_export_csv(payload: JournalExportRequest) -> Response:
    """Ekspor baris jurnal ke file CSV 19 kolom ber-encoding utf-8-sig."""
    csv_bytes = export_journal_rows_to_csv_bytes(payload.rows)
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="news_journal.csv"',
            "Cache-Control": "no-store",
        },
    )


# ==============================================================================
# Helper Keamanan & Deduplikasi Cron (Stateless-Safe + Fallback /tmp)
# ==============================================================================
def _verify_cron_secret(
    settings: AppSettings,
    x_cron_secret: Optional[str],
    authorization: Optional[str],
) -> None:
    """Validasi constant-time CRON_SECRET via header X-Cron-Secret atau Bearer token."""
    if not settings.cron_secret:
        raise HTTPException(
            status_code=503,
            detail=(
                "CRON_SECRET belum dikonfigurasi pada server. "
                "Tambahkan CRON_SECRET di Environment Variables Vercel / .env terlebih dahulu."
            ),
        )

    provided = (x_cron_secret or "").strip()
    if not provided and authorization:
        auth_parts = authorization.strip().split(" ", 1)
        if len(auth_parts) == 2 and auth_parts[0].lower() == "bearer":
            provided = auth_parts[1].strip()

    if not provided or not hmac.compare_digest(provided, settings.cron_secret):
        raise HTTPException(
            status_code=401,
            detail="Autentikasi cron ditolak: header X-Cron-Secret atau Bearer token tidak valid.",
        )


def _cron_state_path(settings: AppSettings) -> Path:
    return settings.state_dir / "cron_sent_keys.json"


def _load_cron_sent_keys(settings: AppSettings) -> list[str]:
    raw = safe_read_json(_cron_state_path(settings), default=[])
    if isinstance(raw, list):
        return [str(item) for item in raw if isinstance(item, str)]
    if isinstance(raw, dict) and isinstance(raw.get("keys"), list):
        return [str(item) for item in raw["keys"] if isinstance(item, str)]
    return []


def _save_cron_sent_keys(settings: AppSettings, keys: Sequence[str]) -> None:
    deduped: list[str] = list(dict.fromkeys(keys))[-CRON_MAX_SAVED_KEYS:]
    with suppress(OSError):
        atomic_write_json(
            _cron_state_path(settings),
            {"updated_at_utc": now_utc().isoformat(), "keys": deduped},
        )


def _compute_bundle_threshold_map(
    bundle_key: str,
    bundle_events: Sequence[CalendarEvent],
    regime: MarketRegime,
) -> Optional[TriggerThresholdMap]:
    """Hitung TriggerThresholdMap bila forecast indikator jangkar tersedia pada jadwal."""
    if bundle_key not in RELEASE_BUNDLES:
        return None
    bundle = RELEASE_BUNDLES[bundle_key]
    forecasts: dict[str, Optional[Decimal]] = {
        evt.indicator_key: evt.forecast
        for evt in bundle_events
        if evt.indicator_key is not None and evt.indicator_key in bundle.weights
    }
    if forecasts.get(bundle.primary_revision_indicator) is None:
        return None
    try:
        return calculate_trigger_thresholds(
            bundle,
            forecasts,
            regime=regime,
            multiplier=Decimal("1.0"),
        )
    except ScoringValidationError:
        return None


def _build_bundle_readings_from_events(
    bundle_key: str,
    bundle_events: Sequence[CalendarEvent],
) -> dict[str, IndicatorReading]:
    """Ubah daftar CalendarEvent satu paket menjadi dict IndicatorReading untuk scoring."""
    bundle = RELEASE_BUNDLES[bundle_key]
    readings: dict[str, IndicatorReading] = {}
    for evt in bundle_events:
        if evt.indicator_key is None or evt.indicator_key not in bundle.weights:
            continue
        if evt.actual is not None and evt.forecast is not None:
            effective_rev = (
                evt.revised_previous if evt.revised_previous is not None else evt.previous
            )
            readings[evt.indicator_key] = IndicatorReading(
                indicator_key=evt.indicator_key,
                actual=evt.actual,
                forecast=evt.forecast,
                old_previous=evt.previous,
                revised_previous=effective_rev,
            )
    return readings


_HARI_ID: dict[int, str] = {
    0: "Senin",
    1: "Selasa",
    2: "Rabu",
    3: "Kamis",
    4: "Jumat",
    5: "Sabtu",
    6: "Minggu",
}
_BULAN_ID_FULL: dict[int, str] = {
    1: "Januari",
    2: "Februari",
    3: "Maret",
    4: "April",
    5: "Mei",
    6: "Juni",
    7: "Juli",
    8: "Agustus",
    9: "September",
    10: "Oktober",
    11: "November",
    12: "Desember",
}


def _format_indonesian_date(dt_utc: datetime) -> str:
    dt_wib = to_wib(dt_utc)
    return f"{_HARI_ID[dt_wib.weekday()]}, {dt_wib.day:02d} {_BULAN_ID_FULL[dt_wib.month]} {dt_wib.year}"


# ==============================================================================
# Endpoint Cron Otomatis (Dipanggil oleh GitHub Actions — Tanpa Sub-Daily Vercel Cron)
# ==============================================================================
@app.post("/api/cron/morning-briefing")
def api_cron_morning_briefing(
    payload: Optional[MorningBriefingRequest] = None,
    x_cron_secret: Optional[str] = Header(default=None, alias="X-Cron-Secret"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> dict[str, Any]:
    """Kirim Morning Briefing harian (07:00 WIB Sen–Jum) ke Telegram."""
    settings = _get_settings()
    _verify_cron_secret(settings, x_cron_secret, authorization)

    req = payload if payload is not None else MorningBriefingRequest()
    current_utc = now_utc()
    today_wib = to_wib(current_utc).date()

    schedule = fetch_enriched_schedule(
        settings,
        force_refresh=True,
        reference_utc=current_utc,
    )
    radar = fetch_non_usd_radar(
        settings,
        include_medium=False,
        currency="ALL",
        force_refresh=False,
        reference_utc=current_utc,
    )

    today_usd = [
        evt
        for evt in schedule.events
        if evt.category in (EventCategory.NUMERIC_BUNDLE, EventCategory.QUALITATIVE_HIGH)
        and to_wib(evt.timestamp_utc).date() == today_wib
    ]
    today_radar = [
        evt
        for evt in radar.events
        if evt.impact_label_id == "TINGGI" and to_wib(evt.timestamp_utc).date() == today_wib
    ]
    today_holidays = [
        h
        for h in schedule.bank_holidays
        if get_holiday_calendar_date(h) == today_wib
    ]
    holiday_labels = [f"{h.country} ({h.title})" for h in today_holidays]

    has_anything = bool(
        today_usd or today_radar or today_holidays or schedule.thin_liquidity_detected
    )
    if not req.send_if_empty and not has_anything:
        return {
            "ok": True,
            "sent": False,
            "dry_run": req.dry_run,
            "skipped": True,
            "reason": "Tidak ada berita Tier-1 USD, FOMC/Fed, Radar Non-USD tinggi, maupun libur bank hari ini.",
            "event_count": 0,
            "usd_event_count": 0,
            "radar_event_count": 0,
            "holiday_count": 0,
            "thin_liquidity_detected": False,
            "checked_at_wib": format_wib(current_utc),
            "preview": "",
        }

    recommended_regime = (
        MarketRegime.THIN_LIQUIDITY if schedule.thin_liquidity_detected else MarketRegime.NORMAL
    )

    # Kumpulkan paket [SERENTAK] & peta ambang pra-rilis untuk paket numerik hari ini
    concurrent_bundle_keys: list[str] = []
    bundle_events_map: dict[str, list[CalendarEvent]] = {}
    for group in schedule.groups:
        if group.is_concurrent_high_impact:
            for bk in group.distinct_bundles:
                if bk not in concurrent_bundle_keys:
                    concurrent_bundle_keys.append(bk)
    for evt in today_usd:
        if evt.category == EventCategory.NUMERIC_BUNDLE and evt.bundle_key:
            bundle_events_map.setdefault(evt.bundle_key, []).append(evt)

    threshold_maps: dict[str, TriggerThresholdMap] = {}
    for bk, evts in bundle_events_map.items():
        tmap = _compute_bundle_threshold_map(bk, evts, recommended_regime)
        if tmap is not None:
            threshold_maps[bk] = tmap

    html_msg = format_morning_briefing_html(
        today_usd,
        today_radar,
        date_wib_label=_format_indonesian_date(current_utc),
        thin_liquidity_detected=schedule.thin_liquidity_detected,
        thin_liquidity_alert=schedule.thin_liquidity_alert,
        holiday_labels=holiday_labels,
        concurrent_bundle_keys=concurrent_bundle_keys,
        threshold_map_by_bundle=threshold_maps,
        web_app_url=settings.web_app_url,
        dry_run=req.dry_run,
    )

    tg_res = TelegramNotifier.from_settings(settings).send_html_message(
        html_msg, dry_run=req.dry_run
    )
    safe_err = (
        sanitize_secrets(tg_res.error, settings.secret_values()) if tg_res.error else None
    )

    return {
        "ok": tg_res.sent or tg_res.dry_run,
        "sent": tg_res.sent,
        "dry_run": tg_res.dry_run,
        "skipped": False,
        "event_count": len(today_usd) + len(today_radar),
        "usd_event_count": len(today_usd),
        "radar_event_count": len(today_radar),
        "holiday_count": len(today_holidays),
        "thin_liquidity_detected": schedule.thin_liquidity_detected,
        "recommended_regime": recommended_regime.value,
        "checked_at_wib": format_wib(current_utc),
        "error": safe_err,
        "preview": tg_res.message_preview,
    }


@app.post("/api/cron/news-watcher")
def api_cron_news_watcher(
    payload: Optional[NewsWatcherRequest] = None,
    x_cron_secret: Optional[str] = Header(default=None, alias="X-Cron-Secret"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> dict[str, Any]:
    """Pengawas otomatis setiap 15 menit: Pengingat T-30m & Auto-Scoring T+0 pasca-rilis."""
    settings = _get_settings()
    _verify_cron_secret(settings, x_cron_secret, authorization)

    req = payload if payload is not None else NewsWatcherRequest()
    current_utc = now_utc()

    # Langkah 1: Baca jadwal dari cache, lalu force-refresh (guard >= 60s) jika ada event dekat (-15m..+35m)
    schedule = fetch_enriched_schedule(
        settings,
        force_refresh=False,
        reference_utc=current_utc,
    )
    has_active_window_event = any(
        evt.category in (EventCategory.NUMERIC_BUNDLE, EventCategory.QUALITATIVE_HIGH)
        and CRON_POST_MIN_SECONDS
        <= (evt.timestamp_utc - current_utc).total_seconds()
        <= CRON_PRE_MAX_SECONDS
        for evt in schedule.events
    )
    if has_active_window_event:
        cache_age_s = (
            (current_utc - schedule.fetched_at_utc).total_seconds()
            if schedule.fetched_at_utc is not None
            else CRON_FORCE_REFRESH_COOLDOWN_SECONDS + 1
        )
        if cache_age_s >= CRON_FORCE_REFRESH_COOLDOWN_SECONDS:
            schedule = fetch_enriched_schedule(
                settings,
                force_refresh=True,
                reference_utc=current_utc,
            )

    local_saved_keys = _load_cron_sent_keys(settings)
    sent_set: set[str] = set(req.already_sent_keys) | set(local_saved_keys)
    newly_sent_keys: list[str] = []
    alerts_sent: list[dict[str, Any]] = []
    errors_list: list[str] = []

    recommended_regime = (
        MarketRegime.THIN_LIQUIDITY if schedule.thin_liquidity_detected else MarketRegime.NORMAL
    )

    for group in schedule.groups:
        delta_s = (group.timestamp_utc - current_utc).total_seconds()

        # ------------------------------------------------------------------
        # 1. Jendela Pengingat Pra-Rilis (5 <= menit <= 35)
        # ------------------------------------------------------------------
        if CRON_PRE_MIN_SECONDS <= delta_s <= CRON_PRE_MAX_SECONDS:
            minutes_until = max(1, int(round(delta_s / 60)))

            # Kelompokkan event numerik per bundle dalam slot agar tidak spam 4 pesan untuk CPI
            numeric_by_bundle: dict[str, list[CalendarEvent]] = {}
            qualitative_events: list[CalendarEvent] = []
            for evt in group.events:
                if evt.category == EventCategory.NUMERIC_BUNDLE and evt.bundle_key:
                    numeric_by_bundle.setdefault(evt.bundle_key, []).append(evt)
                elif evt.category == EventCategory.QUALITATIVE_HIGH:
                    qualitative_events.append(evt)

            for b_key, b_evts in numeric_by_bundle.items():
                bundle_spec = RELEASE_BUNDLES.get(b_key)
                if bundle_spec is None:
                    continue
                if any(f"pre:{e.event_id}" in sent_set for e in b_evts):
                    continue
                rep_evt = next(
                    (
                        e
                        for e in b_evts
                        if e.indicator_key == bundle_spec.primary_revision_indicator
                    ),
                    b_evts[0],
                )
                pre_key = f"pre:{rep_evt.event_id}"
                tmap = _compute_bundle_threshold_map(b_key, b_evts, recommended_regime)
                html_msg = format_pre_release_alert_html(
                    rep_evt.title,
                    category=EventCategory.NUMERIC_BUNDLE,
                    timestamp_wib=rep_evt.timestamp_wib,
                    timestamp_et=rep_evt.timestamp_et,
                    minutes_until=minutes_until,
                    recommended_regime=recommended_regime,
                    forecast_raw=rep_evt.forecast_raw or "-",
                    previous_raw=rep_evt.previous_raw or "-",
                    bundle_name=bundle_spec.display_name,
                    threshold_map=tmap,
                    is_concurrent=group.is_concurrent_high_impact,
                    web_app_url=settings.web_app_url,
                    dry_run=req.dry_run,
                )
                tg_res = TelegramNotifier.from_settings(settings).send_html_message(
                    html_msg, dry_run=req.dry_run
                )
                if tg_res.sent or tg_res.dry_run:
                    sent_set.add(pre_key)
                    newly_sent_keys.append(pre_key)
                    alerts_sent.append(
                        {
                            "type": "pre_release_numeric",
                            "key": pre_key,
                            "bundle_key": b_key,
                            "title": bundle_spec.display_name,
                            "sent": tg_res.sent,
                            "dry_run": tg_res.dry_run,
                            "preview": tg_res.message_preview,
                        }
                    )
                elif tg_res.error:
                    errors_list.append(
                        sanitize_secrets(tg_res.error, settings.secret_values())
                    )

            for q_evt in qualitative_events:
                pre_key = f"pre:{q_evt.event_id}"
                if pre_key in sent_set:
                    continue
                html_msg = format_pre_release_alert_html(
                    q_evt.title,
                    category=EventCategory.QUALITATIVE_HIGH,
                    timestamp_wib=q_evt.timestamp_wib,
                    timestamp_et=q_evt.timestamp_et,
                    minutes_until=minutes_until,
                    recommended_regime=recommended_regime,
                    is_concurrent=group.is_concurrent_high_impact,
                    web_app_url=settings.web_app_url,
                    dry_run=req.dry_run,
                )
                tg_res = TelegramNotifier.from_settings(settings).send_html_message(
                    html_msg, dry_run=req.dry_run
                )
                if tg_res.sent or tg_res.dry_run:
                    sent_set.add(pre_key)
                    newly_sent_keys.append(pre_key)
                    alerts_sent.append(
                        {
                            "type": "pre_release_qualitative",
                            "key": pre_key,
                            "bundle_key": "FOMC_FED",
                            "title": q_evt.title,
                            "sent": tg_res.sent,
                            "dry_run": tg_res.dry_run,
                            "preview": tg_res.message_preview,
                        }
                    )
                elif tg_res.error:
                    errors_list.append(
                        sanitize_secrets(tg_res.error, settings.secret_values())
                    )

        # ------------------------------------------------------------------
        # 2. Jendela Auto-Scoring Pasca-Rilis (-15 <= menit <= 0)
        # ------------------------------------------------------------------
        elif CRON_POST_MIN_SECONDS <= delta_s <= CRON_POST_MAX_SECONDS:
            ts_tag = group.timestamp_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            numeric_by_bundle: dict[str, list[CalendarEvent]] = {}
            for evt in group.events:
                if (
                    evt.category == EventCategory.NUMERIC_BUNDLE
                    and evt.bundle_key
                    and evt.bundle_key in RELEASE_BUNDLES
                ):
                    numeric_by_bundle.setdefault(evt.bundle_key, []).append(evt)

            ready_bundles: list[tuple[str, str, ScoringResult]] = []
            for b_key, b_evts in numeric_by_bundle.items():
                post_key = f"post:{b_key}:{ts_tag}"
                if post_key in sent_set:
                    continue
                readings = _build_bundle_readings_from_events(b_key, b_evts)
                if not readings:
                    continue
                try:
                    scored = evaluate_release(
                        b_key,
                        readings,
                        market_regime=recommended_regime,
                        macro_multiplier=Decimal("1.0"),
                        run_mode=RunMode.AUTO_POLL,
                        timestamp_utc=group.timestamp_utc,
                    )
                except ScoringValidationError as exc:
                    errors_list.append(sanitize_secrets(str(exc), settings.secret_values()))
                    continue
                ready_bundles.append((b_key, post_key, scored))

            if len(ready_bundles) == 1:
                b_key, post_key, scored = ready_bundles[0]
                html_msg = format_post_release_signal_html(
                    scored,
                    web_app_url=settings.web_app_url,
                    dry_run=req.dry_run,
                )
                tg_res = TelegramNotifier.from_settings(settings).send_html_message(
                    html_msg, dry_run=req.dry_run
                )
                if tg_res.sent or tg_res.dry_run:
                    sent_set.add(post_key)
                    newly_sent_keys.append(post_key)
                    alerts_sent.append(
                        {
                            "type": "post_release_single",
                            "key": post_key,
                            "bundle_key": b_key,
                            "final_composite": serialize_decimal(scored.final_composite, places=4),
                            "signal_bias": scored.signal_bias.value,
                            "sent": tg_res.sent,
                            "dry_run": tg_res.dry_run,
                            "preview": tg_res.message_preview,
                        }
                    )
                elif tg_res.error:
                    errors_list.append(
                        sanitize_secrets(tg_res.error, settings.secret_values())
                    )
            elif len(ready_bundles) >= 2:
                cross_eval = evaluate_simultaneous_bundles(
                    [item[2] for item in ready_bundles]
                )
                html_msg = format_post_release_cross_bundle_html(
                    cross_eval,
                    web_app_url=settings.web_app_url,
                    dry_run=req.dry_run,
                )
                tg_res = TelegramNotifier.from_settings(settings).send_html_message(
                    html_msg, dry_run=req.dry_run
                )
                if tg_res.sent or tg_res.dry_run:
                    combined_keys = [item[1] for item in ready_bundles]
                    for pk in combined_keys:
                        sent_set.add(pk)
                        newly_sent_keys.append(pk)
                    alerts_sent.append(
                        {
                            "type": "post_release_simultaneous",
                            "keys": combined_keys,
                            "bundle_keys": [item[0] for item in ready_bundles],
                            "cross_status": cross_eval.status.value,
                            "has_cross_conflict": cross_eval.has_cross_conflict,
                            "sent": tg_res.sent,
                            "dry_run": tg_res.dry_run,
                            "preview": tg_res.message_preview,
                        }
                    )
                elif tg_res.error:
                    errors_list.append(
                        sanitize_secrets(tg_res.error, settings.secret_values())
                    )

    if newly_sent_keys and not req.dry_run:
        _save_cron_sent_keys(settings, [*local_saved_keys, *newly_sent_keys])

    return {
        "ok": len(errors_list) == 0,
        "dry_run": req.dry_run,
        "checked_at_wib": format_wib(current_utc),
        "recommended_regime": recommended_regime.value,
        "newly_sent_keys": newly_sent_keys,
        "alerts_sent": alerts_sent,
        "errors": errors_list,
    }


# ==============================================================================
# Endpoint Mode Auto-Pantau Live & Auto-Isi Tahap 1/Tahap 2 (v2.3.0)
# ==============================================================================
_MANUAL_OPTIONAL_LEADING_IDS: tuple[tuple[str, str, str], ...] = (
    ("CLEVELAND_CPI_NOWCAST", "CPI_PPI", "Model Nowcast eksternal Cleveland Fed (opsional)."),
    ("WTI_GASOLINE_TREND", "CPI_PPI", "Tren harga energi bulanan di luar feed kalender (opsional)."),
    ("CLEVELAND_PCE_NOWCAST", "PCE", "Model Nowcast eksternal Cleveland Fed (opsional)."),
    ("ATLANTA_GDPNOW", "GROWTH", "Model estimasi GDPNow Atlanta Fed (opsional)."),
    ("REDBOOK_RETAIL", "GROWTH", "Indeks mingguan Redbook di luar feed kalender (opsional)."),
)


def _build_qualitative_guidance() -> dict[str, str]:
    """Panduan event-risk kualitatif FOMC/Fed dalam Bahasa Indonesia."""
    return {
        "hawkish": "Nada inflasi membandel, suku bunga ditahan lebih lama, atau menolak pemangkasan bunga cepat -> USD menguat / XAUUSD tertekan.",
        "dovish": "Nada pelemahan tenaga kerja, inflasi melandai, atau membuka ruang pemangkasan bunga -> USD melemah / XAUUSD menguat.",
        "protocol": "Event kualitatif tidak memakai Z-Score numerik. Tunggu 15 menit pasca-rilis/pidato hingga 4 checklist (DXY, US10Y, Spread, Candle M5) terkonfirmasi.",
    }


def _select_live_qualitative_alert(
    groups: Sequence[Any],
    current_utc: datetime,
) -> Optional[dict[str, Any]]:
    """Cari event QUALITATIVE_HIGH terdekat dalam jendela -20m s/d +48 jam."""
    candidates: list[tuple[int, float, CalendarEvent, Any]] = []
    for grp in groups:
        delta_s = (grp.timestamp_utc - current_utc).total_seconds()
        if not (LIVE_ACTIVE_PAST_SECONDS <= delta_s <= LIVE_QUALITATIVE_LOOKAHEAD_SECONDS):
            continue
        for evt in grp.events:
            if evt.category == EventCategory.QUALITATIVE_HIGH:
                # Prioritaskan event dalam jendela aktif (-20m..+60m), lalu terdekat ke depan
                priority = 0 if delta_s <= LIVE_ACTIVE_FUTURE_SECONDS else 1
                candidates.append((priority, abs(delta_s), evt, grp))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    _, _, q_evt, q_grp = candidates[0]
    guidance = _build_qualitative_guidance()
    delta_sec = int((q_grp.timestamp_utc - current_utc).total_seconds())
    return {
        "event_id": q_evt.event_id,
        "title": q_evt.title,
        "timestamp_utc": q_grp.timestamp_utc.isoformat(),
        "timestamp_wib": q_grp.timestamp_wib,
        "timestamp_et": q_grp.timestamp_et,
        "seconds_until_release": delta_sec,
        "is_concurrent": q_grp.is_concurrent_high_impact,
        "hawkish_summary": guidance["hawkish"],
        "dovish_summary": guidance["dovish"],
        "protocol": guidance["protocol"],
    }


def _select_live_target_group(
    groups: Sequence[Any],
    current_utc: datetime,
    *,
    requested_bundle_key: Optional[str] = None,
    numeric_only: bool = False,
) -> Optional[Any]:
    """Pilih grup event target untuk Auto-Pantau Live (prioritas jendela -20m..+60m)."""
    allowed_cats = (
        (EventCategory.NUMERIC_BUNDLE,)
        if numeric_only
        else (EventCategory.NUMERIC_BUNDLE, EventCategory.QUALITATIVE_HIGH)
    )
    eligible = [
        g
        for g in groups
        if any(evt.category in allowed_cats for evt in g.events)
    ]
    if not eligible:
        return None

    if requested_bundle_key:
        req_key = requested_bundle_key.strip().upper()
        matched = [
            g
            for g in eligible
            if any(
                (evt.bundle_key or "").upper() == req_key
                or (req_key == "FOMC_FED" and evt.category == EventCategory.QUALITATIVE_HIGH)
                for evt in g.events
            )
        ]
        if matched:
            eligible = matched

    active_window = [
        g
        for g in eligible
        if LIVE_ACTIVE_PAST_SECONDS
        <= (g.timestamp_utc - current_utc).total_seconds()
        <= LIVE_ACTIVE_FUTURE_SECONDS
    ]
    if active_window:
        active_window.sort(
            key=lambda g: (
                abs((g.timestamp_utc - current_utc).total_seconds()),
                0 if any(e.category == EventCategory.NUMERIC_BUNDLE for e in g.events) else 1,
            )
        )
        return active_window[0]

    upcoming = [g for g in eligible if (g.timestamp_utc - current_utc).total_seconds() > 0]
    if upcoming:
        upcoming.sort(key=lambda g: g.timestamp_utc)
        return upcoming[0]

    # Tidak ada jadwal tersisa minggu ini: tampilkan rilis Tier-1/FOMC terbaru
    eligible.sort(key=lambda g: g.timestamp_utc, reverse=True)
    return eligible[0]


@app.get("/api/live-watch")
def api_live_watch(
    bundle_key: Optional[str] = Query(default=None),
    regime: Optional[str] = Query(default=None),
    multiplier: str = Query(default="1.00"),
    force_refresh: bool = Query(default=False),
    pre_release_bias: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    """Pantau target rilis numerik USD & alert kualitatif FOMC secara terpisah + auto-score."""
    settings = _get_settings()
    current_utc = now_utc()

    normalized_bundle_arg: Optional[str] = None
    if bundle_key and bundle_key.strip():
        raw_bk = bundle_key.strip().upper()
        if raw_bk == "FOMC_FED":
            normalized_bundle_arg = "FOMC_FED"
        else:
            try:
                normalized_bundle_arg = resolve_bundle(raw_bk).key
            except KeyError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        validated_mult, _ = validate_macro_multiplier(multiplier, clamp=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    schedule = fetch_live_enriched_schedule(
        settings,
        force_refresh=force_refresh,
        min_refresh_interval_sec=LIVE_MIN_REFRESH_INTERVAL_SECONDS,
        reference_utc=current_utc,
    )

    if regime and regime.strip():
        try:
            active_regime = MarketRegime(regime.strip().upper())
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"Regime pasar tidak dikenal: '{regime}'."
            ) from exc
    else:
        active_regime = (
            MarketRegime.THIN_LIQUIDITY
            if schedule.thin_liquidity_detected
            else MarketRegime.NORMAL
        )

    effective_mult = (
        Decimal("1.00")
        if (active_regime in DEFENSIVE_REGIMES and validated_mult > Decimal("1.00"))
        else validated_mult
    )
    last_synced_wib = (
        format_wib(schedule.fetched_at_utc)
        if schedule.fetched_at_utc is not None
        else format_wib(current_utc)
    )
    detected_holidays = _serialize_detected_holidays(schedule.detected_holidays, current_utc)
    qualitative_alert = _select_live_qualitative_alert(schedule.groups, current_utc)

    # Pisahkan alert kualitatif (FOMC/Fed) dari target paket numerik agar Peta Ambang tetap aktif
    numeric_group = (
        None
        if normalized_bundle_arg == "FOMC_FED"
        else _select_live_target_group(
            schedule.groups,
            current_utc,
            requested_bundle_key=normalized_bundle_arg,
            numeric_only=True,
        )
    )
    qual_only_group = (
        _select_live_target_group(
            schedule.groups,
            current_utc,
            requested_bundle_key="FOMC_FED",
            numeric_only=False,
        )
        if numeric_group is None
        else None
    )

    base_meta = {
        "ok": True,
        "recommended_regime": active_regime.value,
        "effective_multiplier": serialize_decimal(effective_mult, places=2),
        "thin_liquidity_detected": schedule.thin_liquidity_detected,
        "thin_liquidity_alert": schedule.thin_liquidity_alert,
        "detected_holidays": detected_holidays,
        "server_time_utc": current_utc.isoformat(),
        "server_time_wib": format_wib(current_utc),
        "server_time_et": format_et(current_utc),
        "last_synced_wib": last_synced_wib,
        "source": schedule.provider,
        "from_cache": schedule.from_cache,
        "is_stale_cache": schedule.is_stale_cache,
        "warnings": list(schedule.warnings),
        "qualitative_alert": qualitative_alert,
    }

    if numeric_group is None and qual_only_group is not None:
        q_evt = next(
            (e for e in qual_only_group.events if e.category == EventCategory.QUALITATIVE_HIGH),
            qual_only_group.events[0],
        )
        delta_seconds = int((qual_only_group.timestamp_utc - current_utc).total_seconds())
        return {
            **base_meta,
            "watch_state": "QUALITATIVE_ONLY",
            "requested_bundle_matched": normalized_bundle_arg in (None, "FOMC_FED"),
            "target_event": {
                "event_id": q_evt.event_id,
                "title": q_evt.title,
                "category": EventCategory.QUALITATIVE_HIGH.value,
                "bundle_keys": ["FOMC_FED"],
                "primary_bundle_key": "FOMC_FED",
                "pillar_key": None,
                "is_concurrent": qual_only_group.is_concurrent_high_impact,
                "timestamp_utc": qual_only_group.timestamp_utc.isoformat(),
                "timestamp_wib": qual_only_group.timestamp_wib,
                "timestamp_et": qual_only_group.timestamp_et,
                "seconds_until_release": delta_seconds,
            },
            "numeric_target": None,
            "prefilled_components": {},
            "thresholds": {},
            "qualitative_guidance": _build_qualitative_guidance(),
            "auto_signal": None,
        }

    if numeric_group is None:
        return {
            **base_meta,
            "watch_state": "WAITING",
            "requested_bundle_matched": normalized_bundle_arg is None,
            "target_event": None,
            "numeric_target": None,
            "prefilled_components": {},
            "thresholds": {},
            "qualitative_guidance": None,
            "auto_signal": None,
        }

    target_group = numeric_group
    delta_seconds = int((target_group.timestamp_utc - current_utc).total_seconds())
    numeric_by_bundle: dict[str, list[CalendarEvent]] = {}
    for evt in target_group.events:
        if (
            evt.category == EventCategory.NUMERIC_BUNDLE
            and evt.bundle_key
            and evt.bundle_key in RELEASE_BUNDLES
        ):
            numeric_by_bundle.setdefault(evt.bundle_key, []).append(evt)

    ordered_bundle_keys = list(numeric_by_bundle.keys())
    if normalized_bundle_arg and normalized_bundle_arg in ordered_bundle_keys:
        ordered_bundle_keys.remove(normalized_bundle_arg)
        ordered_bundle_keys.insert(0, normalized_bundle_arg)

    prefilled_components: dict[str, dict[str, dict[str, Any]]] = {}
    thresholds_out: dict[str, dict[str, Any]] = {}
    ready_bundles: list[tuple[str, dict[str, IndicatorReading]]] = []
    anchor_ready_any = False

    for b_key in ordered_bundle_keys:
        b_spec = RELEASE_BUNDLES[b_key]
        b_evts = numeric_by_bundle[b_key]
        comp_map: dict[str, dict[str, Any]] = {}
        forecasts_map: dict[str, Optional[Decimal]] = {}

        for evt in b_evts:
            if evt.indicator_key is None or evt.indicator_key not in b_spec.weights:
                continue
            eff_rev = evt.revised_previous if evt.revised_previous is not None else evt.previous
            comp_map[evt.indicator_key] = {
                "actual": serialize_decimal(evt.actual),
                "forecast": serialize_decimal(evt.forecast),
                "old_previous": serialize_decimal(evt.previous),
                "revised_previous": serialize_decimal(eff_rev),
                "actual_raw": evt.actual_raw or "-",
                "forecast_raw": evt.forecast_raw or "-",
                "previous_raw": evt.previous_raw or "-",
            }
            forecasts_map[evt.indicator_key] = evt.forecast

        prefilled_components[b_key] = comp_map

        if forecasts_map.get(b_spec.primary_revision_indicator) is not None:
            try:
                tmap = calculate_trigger_thresholds(
                    b_spec,
                    forecasts_map,
                    regime=active_regime,
                    multiplier=validated_mult,
                )
                thresholds_out[b_key] = _serialize_threshold_map(tmap)
            except ScoringValidationError:
                thresholds_out.pop(b_key, None)

        anchor_entry = comp_map.get(b_spec.primary_revision_indicator)
        if (
            anchor_entry is not None
            and anchor_entry["actual"] is not None
            and anchor_entry["forecast"] is not None
        ):
            anchor_ready_any = True

        readings = _build_bundle_readings_from_events(b_key, b_evts)
        if readings:
            ready_bundles.append((b_key, readings))

    if anchor_ready_any and ready_bundles:
        watch_state = "ACTUAL_READY"
    elif LIVE_ACTIVE_PAST_SECONDS <= delta_seconds <= 0:
        watch_state = "POLLING_ACTUAL"
    elif 0 < delta_seconds <= LIVE_ARMED_SECONDS:
        watch_state = "ARMED"
    else:
        watch_state = "WAITING"

    auto_signal: Optional[dict[str, Any]] = None
    if watch_state == "ACTUAL_READY":
        pre_bias = _parse_pre_release_bias(pre_release_bias)
        scored_results: list[ScoringResult] = []
        for b_key, readings in ready_bundles:
            try:
                scored = evaluate_release(
                    b_key,
                    readings,
                    market_regime=active_regime,
                    macro_multiplier=validated_mult,
                    run_mode=RunMode.AUTO_POLL,
                    timestamp_utc=target_group.timestamp_utc,
                )
                scored_results.append(scored)
            except ScoringValidationError:
                continue

        if scored_results:
            cross_eval = (
                evaluate_simultaneous_bundles(scored_results)
                if len(scored_results) >= 2
                else None
            )
            serialized_results = [
                _serialize_scoring_result(res, dry_run=False, pre_release_bias=pre_bias)
                for res in scored_results
            ]
            serialized_cross = (
                _serialize_cross_bundle(cross_eval, dry_run=False)
                if cross_eval is not None
                else None
            )
            auto_signal = {
                "is_simultaneous": len(scored_results) >= 2,
                "primary_result": serialized_results[0],
                "results": serialized_results,
                "cross_bundle": serialized_cross,
                "journal_rows": [item["journal_row"] for item in serialized_results],
                "checklist": list(PRE_EXECUTION_CHECKLIST),
            }

    primary_bk = ordered_bundle_keys[0]
    target_title = (
        " + ".join(RELEASE_BUNDLES[k].display_name for k in ordered_bundle_keys)
        if len(ordered_bundle_keys) >= 2
        else RELEASE_BUNDLES[primary_bk].display_name
    )
    target_event_payload = {
        "event_id": f"live:{'+'.join(ordered_bundle_keys)}:{target_group.timestamp_utc.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "title": target_title,
        "category": EventCategory.NUMERIC_BUNDLE.value,
        "bundle_keys": ordered_bundle_keys,
        "primary_bundle_key": primary_bk,
        "pillar_key": BUNDLE_TO_PILLAR.get(primary_bk),
        "is_concurrent": len(ordered_bundle_keys) >= 2 or target_group.is_concurrent_high_impact,
        "timestamp_utc": target_group.timestamp_utc.isoformat(),
        "timestamp_wib": target_group.timestamp_wib,
        "timestamp_et": target_group.timestamp_et,
        "seconds_until_release": delta_seconds,
    }
    numeric_target_payload = {
        **target_event_payload,
        "watch_state": watch_state,
        "prefilled_components": prefilled_components,
        "thresholds": thresholds_out,
        "auto_signal": auto_signal,
    }

    requested_bundle_matched = (
        normalized_bundle_arg is None
        or normalized_bundle_arg in ordered_bundle_keys
    )

    return {
        **base_meta,
        "watch_state": watch_state,
        "requested_bundle_matched": requested_bundle_matched,
        "target_event": target_event_payload,
        "numeric_target": numeric_target_payload,
        "prefilled_components": prefilled_components,
        "thresholds": thresholds_out,
        "qualitative_guidance": None,
        "auto_signal": auto_signal,
    }


@app.get("/api/leading-indicators/auto")
def api_leading_indicators_auto(
    force_refresh: bool = Query(default=False),
) -> dict[str, Any]:
    """Klasifikasikan otomatis indikator pendukung Tahap 1 dari feed Biquote + ForexFactory."""
    settings = _get_settings()
    current_utc = now_utc()
    classified, schedule = fetch_auto_leading_indicators(
        settings,
        force_refresh=force_refresh,
        reference_utc=current_utc,
    )

    manual_optional = [
        {
            "indicator_id": ind_id,
            "pillar": pillar,
            "source": "MANUAL_OPTIONAL",
            "reason": reason,
        }
        for ind_id, pillar, reason in _MANUAL_OPTIONAL_LEADING_IDS
    ]

    return {
        "ok": True,
        "server_time_wib": format_wib(current_utc),
        "source": schedule.provider,
        "from_cache": schedule.from_cache,
        "indicators": classified,
        "manual_optional": manual_optional,
        "warnings": list(schedule.warnings),
    }


# Sajikan frontend statis dari public/ saat dijalankan lokal via `uvicorn api.index:app`
PUBLIC_DIR: Path = ROOT_DIR / "public"
if PUBLIC_DIR.exists():
    app.mount("/", StaticFiles(directory=str(PUBLIC_DIR), html=True), name="public")
