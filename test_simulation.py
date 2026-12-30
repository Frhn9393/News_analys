"""Suite verifikasi & simulasi visual lengkap untuk Sistem Analisis Berita XAUUSD.

Dapat dijalankan melalui:
  - pytest -v test_simulation.py
  - python test_simulation.py
"""

from __future__ import annotations

import csv
import io
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import requests
from fastapi.testclient import TestClient
from rich.console import Console
from rich.rule import Rule

from api.index import app as fastapi_app
from config import (
    INDICATORS,
    NON_USD_RADAR_CURRENCIES,
    RELEASE_BUNDLES,
    load_settings,
    resolve_bundle,
    validate_macro_multiplier,
)
from data_fetcher import (
    BiquoteProvider,
    ForexFactoryProvider,
    ProcessedEventStore,
    classify_xau_event,
    clear_memory_cache,
    detect_thin_liquidity_from_holidays,
    enrich_schedule_with_forexfactory,
    extract_prefill_for_bundle,
    fetch_non_usd_radar,
    map_event_title_to_indicator,
    parse_non_usd_radar_events,
    poll_for_bundle_release,
    should_bypass_schedule_cache,
)
from logger import JOURNAL_COLUMNS, JournalLogger
from models import (
    ConfluenceTag,
    CrossBundleStatus,
    EventCategory,
    IndicatorReading,
    MagnitudeTier,
    MarketRegime,
    PreReleaseBias,
    RunMode,
    SignalBias,
    UnitType,
)
from notifier import (
    TelegramNotifier,
    build_cross_bundle_telegram_html,
    build_telegram_html,
    render_terminal_dashboard,
)
from scoring_engine import (
    ScoringValidationError,
    calculate_trigger_thresholds,
    evaluate_confluence,
    evaluate_cross_bundle_conflict,
    evaluate_release,
)
from utils import (
    TZ_ET,
    TZ_UTC,
    check_plausibility,
    et_to_wib,
    format_et,
    format_indicator_value,
    format_wib,
    parse_economic_value,
    quantize_decimal,
    sanitize_secrets,
)


# ==============================================================================
# 1. Skenario PPI AS (Core Forecast 0.2%, Headline Forecast -0.2%)
# ==============================================================================
def _evaluate_ppi_scenarios() -> tuple[Any, Any, Any]:
    """Evaluasi skenario PPI AS: Bullish, Bearish, dan Konflik/Campuran."""
    bullish_res = evaluate_release(
        "PPI_BUNDLE",
        {
            "CORE_PPI_MOM": IndicatorReading(
                "CORE_PPI_MOM",
                actual=Decimal("0.0"),
                forecast=Decimal("0.2"),
                old_previous=Decimal("0.3"),
                revised_previous=Decimal("0.3"),
            ),
            "HEADLINE_PPI_MOM": IndicatorReading(
                "HEADLINE_PPI_MOM",
                actual=Decimal("-0.5"),
                forecast=Decimal("-0.2"),
            ),
        },
        market_regime=MarketRegime.NORMAL,
        run_mode=RunMode.SIMULATION,
    )
    bearish_res = evaluate_release(
        "PPI_BUNDLE",
        {
            "CORE_PPI_MOM": IndicatorReading(
                "CORE_PPI_MOM",
                actual=Decimal("0.5"),
                forecast=Decimal("0.2"),
                old_previous=Decimal("0.2"),
                revised_previous=Decimal("0.2"),
            ),
            "HEADLINE_PPI_MOM": IndicatorReading(
                "HEADLINE_PPI_MOM",
                actual=Decimal("0.2"),
                forecast=Decimal("-0.2"),
            ),
        },
        market_regime=MarketRegime.NORMAL,
        run_mode=RunMode.SIMULATION,
    )
    conflict_res = evaluate_release(
        "PPI_BUNDLE",
        {
            "CORE_PPI_MOM": IndicatorReading(
                "CORE_PPI_MOM",
                actual=Decimal("0.4"),
                forecast=Decimal("0.2"),
            ),
            "HEADLINE_PPI_MOM": IndicatorReading(
                "HEADLINE_PPI_MOM",
                actual=Decimal("-0.5"),
                forecast=Decimal("-0.2"),
            ),
        },
        market_regime=MarketRegime.NORMAL,
        run_mode=RunMode.SIMULATION,
    )
    return bullish_res, bearish_res, conflict_res


def test_ppi_scenarios_bullish_bearish_and_conflict() -> None:
    """Verifikasi output Bullish, Bearish, dan Konflik untuk paket PPI AS."""
    bullish_res, bearish_res, conflict_res = _evaluate_ppi_scenarios()

    assert bullish_res.primary_composite == Decimal("-1.06")
    assert bullish_res.final_composite == Decimal("-1.06")
    assert bullish_res.magnitude == MagnitudeTier.MODERATE
    assert bullish_res.signal_bias == SignalBias.BULLISH
    assert not bullish_res.has_hard_conflict

    assert bearish_res.primary_composite == Decimal("1.53")
    assert bearish_res.final_composite == Decimal("1.53")
    assert bearish_res.magnitude == MagnitudeTier.STRONG
    assert bearish_res.signal_bias == SignalBias.BEARISH
    assert not bearish_res.has_hard_conflict

    assert conflict_res.has_hard_conflict is True
    assert conflict_res.signal_bias == SignalBias.CONFLICT
    assert len(conflict_res.conflict_reasons) == 1


# ==============================================================================
# 2. Uji Presisi Batas IEEE-754 (Decimal Eksak)
# ==============================================================================
def test_exact_decimal_ieee754_boundary() -> None:
    """(0.3% - 0.2%) / 0.2% WAJIB persis Decimal('0.50') dan memicu BEARISH."""
    assert (0.3 - 0.2) / 0.2 < 0.5

    actual_parsed = parse_economic_value("0.3%", UnitType.PERCENT)
    forecast_parsed = parse_economic_value("0.2%", UnitType.PERCENT)
    assert actual_parsed is not None and forecast_parsed is not None

    res = evaluate_release(
        "PPI_BUNDLE",
        {
            "CORE_PPI_MOM": IndicatorReading(
                "CORE_PPI_MOM",
                actual=actual_parsed.value,
                forecast=forecast_parsed.value,
            )
        },
        market_regime=MarketRegime.NORMAL,
        run_mode=RunMode.SIMULATION,
    )
    core_comp = next(c for c in res.components if c.indicator_key == "CORE_PPI_MOM")
    assert core_comp.z_score == Decimal("0.50")
    assert quantize_decimal(core_comp.z_score, 2) == Decimal("0.50")
    assert str(quantize_decimal(res.final_composite, 2)) == "0.50"
    assert res.final_composite == Decimal("0.50")
    assert res.magnitude == MagnitudeTier.MODERATE
    assert res.signal_bias == SignalBias.BEARISH


# ==============================================================================
# 3. Uji Keamanan Nilai Nol (0.0% & -0.0%)
# ==============================================================================
def test_zero_value_safety() -> None:
    """Nilai 0.0% (dan -0.0%) valid sebagai data rilis, tidak pernah dianggap hilang."""
    parsed_zero = parse_economic_value("0.0%", UnitType.PERCENT)
    assert parsed_zero is not None
    assert parsed_zero.value == Decimal("0")

    # Pastikan -0.0% tidak pernah tampil sebagai '-0.0%'
    parsed_neg_zero = parse_economic_value("-0,0%", UnitType.PERCENT)
    assert parsed_neg_zero is not None
    assert format_indicator_value(parsed_neg_zero.value, UnitType.PERCENT) == "0.0%"

    res_vs_positive = evaluate_release(
        "PPI_BUNDLE",
        {
            "CORE_PPI_MOM": IndicatorReading(
                "CORE_PPI_MOM",
                actual=parsed_zero.value,
                forecast=Decimal("0.2"),
            )
        },
        market_regime=MarketRegime.NORMAL,
    )
    core_comp = next(c for c in res_vs_positive.components if c.indicator_key == "CORE_PPI_MOM")
    assert core_comp.is_active is True
    assert core_comp.actual == Decimal("0")
    assert core_comp.z_score == Decimal("-1.0")
    assert res_vs_positive.signal_bias == SignalBias.BULLISH

    res_zero_zero = evaluate_release(
        "PPI_BUNDLE",
        {
            "CORE_PPI_MOM": IndicatorReading(
                "CORE_PPI_MOM",
                actual=Decimal("0.0"),
                forecast=Decimal("0.0"),
            )
        },
        market_regime=MarketRegime.NORMAL,
    )
    assert res_zero_zero.final_composite == Decimal("0")
    assert res_zero_zero.signal_bias == SignalBias.NO_TRADE


# ==============================================================================
# 4. Uji Polaritas Terbalik (Unemployment Rate & Initial Jobless Claims)
# ==============================================================================
def test_inverse_polarity_indicators() -> None:
    """Kenaikan Unemployment Rate dan Jobless Claims WAJIB menjadi Bullish XAUUSD."""
    unemp_res = evaluate_release(
        "UNEMPLOYMENT_RATE",
        {
            "UNEMPLOYMENT_RATE": IndicatorReading(
                "UNEMPLOYMENT_RATE",
                actual=Decimal("4.3"),
                forecast=Decimal("4.1"),
            )
        },
        market_regime=MarketRegime.NORMAL,
    )
    assert unemp_res.final_composite == Decimal("-2.0")
    assert unemp_res.magnitude == MagnitudeTier.EXTREME
    assert unemp_res.signal_bias == SignalBias.BULLISH

    claims_res = evaluate_release(
        "INITIAL_JOBLESS_CLAIMS_RELEASE",
        {
            "INITIAL_JOBLESS_CLAIMS": IndicatorReading(
                "INITIAL_JOBLESS_CLAIMS",
                actual=Decimal("245"),
                forecast=Decimal("215"),
            )
        },
        market_regime=MarketRegime.NORMAL,
    )
    assert claims_res.final_composite == Decimal("-2.5")
    assert claims_res.magnitude == MagnitudeTier.EXTREME
    assert claims_res.signal_bias == SignalBias.BULLISH


# ==============================================================================
# 5. Uji Filter Konflik Dua Tingkat (NFP)
# ==============================================================================
def _evaluate_nfp_conflict_scenarios() -> tuple[Any, Any, Any]:
    """Evaluasi konflik keras, divergensi minor lunak, dan konflik minor ekstrem NFP."""
    hard_conflict = evaluate_release(
        "NFP_BUNDLE",
        {
            "NFP": IndicatorReading("NFP", actual=Decimal("250"), forecast=Decimal("180")),
            "UNEMPLOYMENT_RATE": IndicatorReading(
                "UNEMPLOYMENT_RATE", actual=Decimal("4.3"), forecast=Decimal("4.1")
            ),
            "AVG_HOURLY_EARNINGS_MOM": IndicatorReading(
                "AVG_HOURLY_EARNINGS_MOM", actual=Decimal("0.3"), forecast=Decimal("0.3")
            ),
        },
        market_regime=MarketRegime.NORMAL,
        run_mode=RunMode.SIMULATION,
    )
    soft_div = evaluate_release(
        "NFP_BUNDLE",
        {
            "NFP": IndicatorReading("NFP", actual=Decimal("250"), forecast=Decimal("180")),
            "UNEMPLOYMENT_RATE": IndicatorReading(
                "UNEMPLOYMENT_RATE", actual=Decimal("3.9"), forecast=Decimal("4.1")
            ),
            "AVG_HOURLY_EARNINGS_MOM": IndicatorReading(
                "AVG_HOURLY_EARNINGS_MOM", actual=Decimal("0.2"), forecast=Decimal("0.3")
            ),
        },
        market_regime=MarketRegime.NORMAL,
        run_mode=RunMode.SIMULATION,
    )
    minor_extreme = evaluate_release(
        "NFP_BUNDLE",
        {
            "NFP": IndicatorReading("NFP", actual=Decimal("250"), forecast=Decimal("180")),
            "UNEMPLOYMENT_RATE": IndicatorReading(
                "UNEMPLOYMENT_RATE", actual=Decimal("3.9"), forecast=Decimal("4.1")
            ),
            "AVG_HOURLY_EARNINGS_MOM": IndicatorReading(
                "AVG_HOURLY_EARNINGS_MOM", actual=Decimal("0.1"), forecast=Decimal("0.3")
            ),
        },
        market_regime=MarketRegime.NORMAL,
    )
    return hard_conflict, soft_div, minor_extreme


def test_nfp_two_tier_conflict_filter() -> None:
    """Verifikasi konflik utama-vs-utama, divergensi minor lunak, dan konflik minor ekstrem."""
    hard_conflict, soft_div, minor_extreme = _evaluate_nfp_conflict_scenarios()

    assert hard_conflict.has_hard_conflict is True
    assert hard_conflict.signal_bias == SignalBias.CONFLICT

    assert soft_div.has_hard_conflict is False
    assert soft_div.signal_bias == SignalBias.BEARISH
    assert any("PERINGATAN: DIVERGENSI KOMPONEN MINOR" in w for w in soft_div.warnings)

    assert minor_extreme.has_hard_conflict is True
    assert minor_extreme.signal_bias == SignalBias.CONFLICT


# ==============================================================================
# 6. Uji Revisi Aditif & Peringatan Revisi Berlawanan Arah
# ==============================================================================
def test_additive_revision_and_opposing_warning() -> None:
    """Revisi tetap tidak mendilusi skor; revisi -2.0sigma berlawanan meredam skor + beri peringatan."""
    clean_res = evaluate_release(
        "PPI_BUNDLE",
        {
            "CORE_PPI_MOM": IndicatorReading(
                "CORE_PPI_MOM",
                actual=Decimal("0.5"),
                forecast=Decimal("0.2"),
                old_previous=Decimal("0.4"),
                revised_previous=Decimal("0.4"),
            )
        },
        market_regime=MarketRegime.NORMAL,
    )
    assert clean_res.primary_composite == Decimal("1.5")
    assert clean_res.revision_contribution == Decimal("0.00")
    assert clean_res.raw_composite == Decimal("1.5")
    assert not any("REVISI BESAR BERLAWANAN ARAH" in w for w in clean_res.warnings)

    revised_res = evaluate_release(
        "PPI_BUNDLE",
        {
            "CORE_PPI_MOM": IndicatorReading(
                "CORE_PPI_MOM",
                actual=Decimal("0.5"),
                forecast=Decimal("0.2"),
                old_previous=Decimal("0.4"),
                revised_previous=Decimal("0.0"),
            )
        },
        market_regime=MarketRegime.NORMAL,
    )
    assert revised_res.revision_z_score == Decimal("-2.0")
    assert revised_res.revision_contribution == Decimal("-0.30")
    assert revised_res.raw_composite == Decimal("1.20")
    assert revised_res.final_composite == Decimal("1.20")
    assert revised_res.signal_bias == SignalBias.BEARISH
    assert any("PERINGATAN: REVISI BESAR BERLAWANAN ARAH" in w for w in revised_res.warnings)


# ==============================================================================
# 7. Uji Asimetri Regime (GEOPOLITICAL_RISK)
# ==============================================================================
def _evaluate_regime_asymmetry_scenarios() -> tuple[Any, Any]:
    """Evaluasi skor +0.65 dan -0.65 pada regime GEOPOLITICAL_RISK."""
    pos_res = evaluate_release(
        "PPI_BUNDLE",
        {
            "CORE_PPI_MOM": IndicatorReading(
                "CORE_PPI_MOM", actual=Decimal("0.33"), forecast=Decimal("0.20")
            )
        },
        market_regime=MarketRegime.GEOPOLITICAL_RISK,
        run_mode=RunMode.SIMULATION,
    )
    neg_res = evaluate_release(
        "PPI_BUNDLE",
        {
            "CORE_PPI_MOM": IndicatorReading(
                "CORE_PPI_MOM", actual=Decimal("0.07"), forecast=Decimal("0.20")
            )
        },
        market_regime=MarketRegime.GEOPOLITICAL_RISK,
        run_mode=RunMode.SIMULATION,
    )
    return pos_res, neg_res


def test_regime_asymmetry_geopolitical_risk() -> None:
    """Pada GEOPOLITICAL_RISK, +0.65 -> TIDAK ENTRY sedangkan -0.65 -> BULLISH VALID."""
    pos_res, neg_res = _evaluate_regime_asymmetry_scenarios()
    assert pos_res.final_composite == Decimal("0.65")
    assert pos_res.signal_bias == SignalBias.NO_TRADE

    assert neg_res.final_composite == Decimal("-0.65")
    assert neg_res.signal_bias == SignalBias.BULLISH


# ==============================================================================
# 8. Uji Parser Lintas-Lokal, Satuan, Pengali Koma ID & Batas Wajar
# ==============================================================================
def test_locale_unit_parser_and_plausibility() -> None:
    """Verifikasi koma desimal, persen negatif, akhiran K/M, ribuan mentah, dan batas wajar."""
    p1 = parse_economic_value("0,3%", UnitType.PERCENT)
    assert p1 is not None and p1.value == Decimal("0.3")

    p2 = parse_economic_value("-0.2%", UnitType.PERCENT)
    assert p2 is not None and p2.value == Decimal("-0.2")

    p3 = parse_economic_value("-0,2%", UnitType.PERCENT)
    assert p3 is not None and p3.value == Decimal("-0.2")

    p4 = parse_economic_value("250K", UnitType.THOUSANDS)
    assert p4 is not None and p4.value == Decimal("250")

    p5 = parse_economic_value("250,000", UnitType.THOUSANDS)
    assert p5 is not None and p5.value == Decimal("250")
    assert p5.normalization_note is not None
    assert "250" in p5.normalization_note

    p6 = parse_economic_value("1.2M", UnitType.THOUSANDS)
    assert p6 is not None and p6.value == Decimal("1200.0")
    assert p6.normalization_note is not None

    # Pengali makro mendukung koma desimal gaya Indonesia ("1,5") & alias paket pendek ("ppi")
    mult_id, mult_warn = validate_macro_multiplier("1,5", clamp=False)
    assert mult_id == Decimal("1.5") and mult_warn is None
    assert resolve_bundle("ppi").key == "PPI_BUNDLE"
    assert resolve_bundle("retail").key == "RETAIL_SALES_BUNDLE"

    ok_check = check_plausibility("CORE_CPI_MOM", Decimal("0.3"))
    assert ok_check.is_plausible is True

    bad_cpi = check_plausibility("CORE_CPI_MOM", Decimal("5.5"))
    assert bad_cpi.is_plausible is False
    assert bad_cpi.message is not None

    bad_nfp = check_plausibility("NFP", Decimal("2500"))
    assert bad_nfp.is_plausible is False


# ==============================================================================
# 9. Uji Konversi DST, Escaping HTML Telegram & Sensor Rahasia
# ==============================================================================
def test_dst_conversion_html_escaping_and_secret_sanitization() -> None:
    """Verifikasi EST (+12j) vs EDT (+11j), escape HTML, ok=false, dan sensor token bot."""
    winter_et = datetime(2026, 1, 15, 8, 30, 0, tzinfo=TZ_ET)
    winter_wib = et_to_wib(winter_et)
    assert winter_et.strftime("%Z") == "EST"
    assert winter_wib.hour == 20 and winter_wib.minute == 30
    assert "EST" in format_et(winter_et)
    assert "20:30:00 WIB" in format_wib(winter_et)

    summer_et = datetime(2026, 7, 15, 8, 30, 0, tzinfo=TZ_ET)
    summer_wib = et_to_wib(summer_et)
    assert summer_et.strftime("%Z") == "EDT"
    assert summer_wib.hour == 19 and summer_wib.minute == 30
    assert "EDT" in format_et(summer_et)
    assert "19:30:00 WIB" in format_wib(summer_et)

    res = evaluate_release(
        "ISM_SERVICES_PMI_RELEASE",
        {
            "ISM_SERVICES_PMI": IndicatorReading(
                "ISM_SERVICES_PMI", actual=Decimal("54.5"), forecast=Decimal("51.5")
            )
        },
        extra_warnings=('Tes <script>alert("xss")</script> & DXY > 105',),
    )
    html_msg = build_telegram_html(res)
    assert "<script>" not in html_msg
    assert "&lt;script&gt;" in html_msg
    assert "&amp; DXY &gt; 105" in html_msg
    assert "[ ] Arah DXY Terkonfirmasi" in html_msg

    fake_token = "987654321:AAFakeSecretToken_XYZ123456"
    mock_session = MagicMock()
    mock_session.post.side_effect = requests.ConnectionError(
        f"Gagal menghubungi https://api.telegram.org/bot{fake_token}/sendMessage"
    )
    notifier = TelegramNotifier(
        bot_token=fake_token,
        chat_id="111222333",
        enabled=True,
        session=mock_session,
    )
    dispatch_res = notifier.send_scoring_alert(res, dry_run=False)
    assert dispatch_res.sent is False
    assert dispatch_res.attempts == 2
    assert dispatch_res.error is not None
    assert fake_token not in dispatch_res.error
    assert "[REDACTED]" in dispatch_res.error

    # Cek penanganan HTTP 200 dengan body {"ok": false}
    mock_ok_false = MagicMock()
    resp_ok_false = MagicMock()
    resp_ok_false.status_code = 200
    resp_ok_false.json.return_value = {"ok": False, "description": "Bad Request: chat not found"}
    mock_ok_false.post.return_value = resp_ok_false
    notifier_2 = TelegramNotifier(fake_token, "999", session=mock_ok_false)
    res_ok_false = notifier_2.send_scoring_alert(res, dry_run=False)
    assert res_ok_false.sent is False
    assert res_ok_false.error is not None and "ok=false" in res_ok_false.error

    raw_err = "GET https://finnhub.io/api/v1/calendar/economic?token=SUPERSECRET999 failed"
    clean_err = sanitize_secrets(raw_err, ["SUPERSECRET999"])
    assert "SUPERSECRET999" not in clean_err


# ==============================================================================
# 10. Uji Normalisasi Dinamis Indikator Tunggal (ISM Services PMI)
# ==============================================================================
def test_single_indicator_ism_services_pmi() -> None:
    """ISM Services PMI dievaluasi bersih pada bobot normalisasi persis 1.00."""
    res = evaluate_release(
        resolve_bundle("ISM_SERVICES_PMI"),
        {
            "ISM_SERVICES_PMI": IndicatorReading(
                "ISM_SERVICES_PMI",
                actual=Decimal("54.5"),
                forecast=Decimal("51.5"),
                old_previous=Decimal("51.0"),
                revised_previous=Decimal("51.0"),
            )
        },
        market_regime=MarketRegime.NORMAL,
    )
    assert len(res.components) == 1
    comp = res.components[0]
    assert comp.normalized_weight == Decimal("1.00")
    assert comp.z_score == Decimal("2.0")
    assert res.final_composite == Decimal("2.0")
    assert res.magnitude == MagnitudeTier.EXTREME
    assert res.signal_bias == SignalBias.BEARISH


# ==============================================================================
# 11. Uji Proteksi Tambahan (Anomali ±5.00, Dry-Run, Dedup, Cache, Biquote)
# ==============================================================================
def test_anomaly_zscore_cap_and_validation() -> None:
    """Z-score > 5.00 WAJIB dibatasi ±5.00 dengan peringatan anomali."""
    res = evaluate_release(
        "CPI_BUNDLE",
        {
            "CORE_CPI_MOM": IndicatorReading(
                "CORE_CPI_MOM", actual=Decimal("1.2"), forecast=Decimal("0.3")
            )
        },
    )
    core_comp = next(c for c in res.components if c.indicator_key == "CORE_CPI_MOM")
    assert core_comp.was_capped is True
    assert core_comp.z_score == Decimal("5.00")
    assert res.final_composite == Decimal("5.00")
    assert any("PERINGATAN: ANOMALI Z-SCORE DIBATASI ±5.00 (VERIFIKASI DATA)" in w for w in res.warnings)

    try:
        evaluate_release(
            "PPI_BUNDLE",
            {"CORE_PPI_MOM": IndicatorReading("CORE_PPI_MOM", actual=None, forecast=Decimal("0.2"))},
        )
        raise AssertionError("Seharusnya memunculkan ScoringValidationError jika 0 komponen aktif")
    except ScoringValidationError:
        assert True


def test_dry_run_isolation_and_csv_schema() -> None:
    """dry_run=True memblokir CSV produksi & Telegram, tapi izinkan CSV kustom terpisah."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        prod_csv = tmp_path / "logs" / "news_journal.csv"
        custom_csv = tmp_path / "test_output.csv"
        logger = JournalLogger(prod_csv)

        res = evaluate_release(
            "ISM_SERVICES_PMI_RELEASE",
            {"ISM_SERVICES_PMI": IndicatorReading("ISM_SERVICES_PMI", Decimal("53.0"), Decimal("51.5"))},
        )

        dry_blocked = logger.log_result(res, dry_run=True)
        assert dry_blocked.written is False
        assert not prod_csv.exists()

        dry_same_blocked = logger.log_result(res, dry_run=True, custom_path=prod_csv)
        assert dry_same_blocked.written is False
        assert not prod_csv.exists()

        dry_custom_ok = logger.log_result(res, dry_run=True, custom_path=custom_csv)
        assert dry_custom_ok.written is True
        assert custom_csv.exists()
        with custom_csv.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            assert tuple(reader.fieldnames or ()) == JOURNAL_COLUMNS
            rows = list(reader)
            assert len(rows) == 1
            assert rows[0]["Signal_Bias"] == SignalBias.BEARISH.value

        mock_session = MagicMock()
        notifier = TelegramNotifier("123456:Token", "999", session=mock_session)
        tg = notifier.send_scoring_alert(res, dry_run=True)
        assert tg.dry_run is True
        assert tg.sent is False
        assert mock_session.post.call_count == 0


def test_ff_mapping_stale_cache_fallback_and_concurrent_grouping() -> None:
    """Verifikasi pemetaan judul FF, fallback cache lama saat HTTP 429, dan rilis serentak."""
    assert map_event_title_to_indicator("Core CPI m/m") == "CORE_CPI_MOM"
    assert map_event_title_to_indicator("CPI m/m") == "HEADLINE_CPI_MOM"
    assert map_event_title_to_indicator("Core PPI m/m") == "CORE_PPI_MOM"
    assert map_event_title_to_indicator("PPI m/m") == "HEADLINE_PPI_MOM"
    assert map_event_title_to_indicator("Core PCE Price Index m/m") == "CORE_PCE_MOM"
    assert map_event_title_to_indicator("Non-Farm Employment Change") == "NFP"
    assert map_event_title_to_indicator("Unemployment Claims") == "INITIAL_JOBLESS_CLAIMS"
    assert map_event_title_to_indicator("Advance GDP q/q") == "GDP_QOQ"
    assert map_event_title_to_indicator("Prelim GDP q/q") == "GDP_QOQ"
    assert map_event_title_to_indicator("Final GDP q/q") == "GDP_QOQ"
    assert map_event_title_to_indicator("ISM Manufacturing PMI") == "ISM_MFG_PMI"
    assert map_event_title_to_indicator("ISM Services PMI") == "ISM_SERVICES_PMI"

    with tempfile.TemporaryDirectory() as tmp_dir:
        cache_file = Path(tmp_dir) / "ff_calendar.json"
        stale_ts = (datetime.now(TZ_UTC) - timedelta(hours=2)).isoformat()
        sample_payload = {
            "fetched_at_utc": stale_ts,
            "events": [
                {
                    "title": "Core PPI m/m",
                    "country": "USD",
                    "date": "2026-01-15T08:30:00-05:00",
                    "impact": "High",
                    "forecast": "0.2%",
                    "previous": "0.3%",
                },
                {
                    "title": "PPI m/m",
                    "country": "USD",
                    "date": "2026-01-15T08:30:00-05:00",
                    "impact": "High",
                    "forecast": "-0.2%",
                    "previous": "0.1%",
                },
                {
                    "title": "Unemployment Claims",
                    "country": "USD",
                    "date": "2026-01-15T08:30:00-05:00",
                    "impact": "High",
                    "forecast": "215K",
                    "previous": "210K",
                },
            ],
        }
        cache_file.write_text(json.dumps(sample_payload), encoding="utf-8")

        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 429
        mock_session.get.return_value = mock_resp

        provider = ForexFactoryProvider(cache_file, session=mock_session)
        schedule = provider.fetch_schedule(force_refresh=False)
        assert schedule.from_cache is True
        assert schedule.is_stale_cache is True
        assert any("429" in w for w in schedule.warnings)
        assert len(schedule.events) == 3
        assert len(schedule.groups) == 1
        assert schedule.groups[0].is_concurrent_high_impact is True
        assert schedule.groups[0].concurrency_warning is not None
        assert "CONCURRENT HIGH-IMPACT EVENTS" in schedule.groups[0].concurrency_warning


def test_auto_poll_scoped_idempotency() -> None:
    """AUTO_POLL mencegah duplikasi; MANUAL_CLI tidak pernah diblokir."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        state_file = Path(tmp_dir) / "processed_events.json"
        store = ProcessedEventStore(state_file)
        release_ts = datetime(2026, 1, 15, 13, 30, 0, tzinfo=TZ_UTC)
        bundle = RELEASE_BUNDLES["PPI_BUNDLE"]

        mock_provider = MagicMock()
        mock_provider.provider_name = "biquote"
        mock_provider.fetch_live_actuals.return_value = {
            "CORE_PPI_MOM": IndicatorReading("CORE_PPI_MOM", Decimal("0.4"), Decimal("0.2")),
            "HEADLINE_PPI_MOM": IndicatorReading("HEADLINE_PPI_MOM", Decimal("0.1"), Decimal("-0.2")),
        }

        readings_1, err_1 = poll_for_bundle_release(
            mock_provider,
            bundle,
            release_ts,
            store,
            dry_run=False,
            now_fn=lambda: release_ts + timedelta(seconds=2),
            sleep_fn=lambda _: None,
        )
        assert err_1 is None and readings_1 is not None

        readings_2, err_2 = poll_for_bundle_release(
            mock_provider,
            bundle,
            release_ts,
            store,
            dry_run=False,
            now_fn=lambda: release_ts + timedelta(seconds=4),
            sleep_fn=lambda _: None,
        )
        assert readings_2 is None
        assert err_2 is not None and err_2.startswith("DUPLICATE_BLOCKED")

        manual_res = evaluate_release(
            bundle,
            readings_1,
            run_mode=RunMode.MANUAL_CLI,
            timestamp_utc=release_ts,
        )
        assert manual_res.signal_bias == SignalBias.BEARISH


def test_biquote_free_provider_revisions_past_guard_and_filters() -> None:
    """Verifikasi Biquote: filter false-positive, revisedPrevious=0, raw thousands, & cegah berita basi."""
    assert map_event_title_to_indicator("Private Nonfarm Payrolls") is None
    assert map_event_title_to_indicator("U6 Unemployment Rate") is None
    assert map_event_title_to_indicator("Cleveland Fed Median CPI m/m") is None
    assert map_event_title_to_indicator("Core CPI n.s.a. m/m") is None
    assert map_event_title_to_indicator("Real PCE m/m") is None
    assert map_event_title_to_indicator("Initial Jobless Claims 4-Week Average") is None
    assert map_event_title_to_indicator("Nonfarm Payrolls") == "NFP"
    assert map_event_title_to_indicator("ISM Non-Manufacturing PMI") == "ISM_SERVICES_PMI"

    # Normalisasi ribuan mentah + keamanan NaN pada Biquote
    assert BiquoteProvider._parse_biquote_number(250000, "NFP", "none") == Decimal("250")
    assert BiquoteProvider._parse_biquote_number(float("nan"), "NFP", "thousands") is None

    with tempfile.TemporaryDirectory() as tmp_dir:
        cache_file = Path(tmp_dir) / "biquote_calendar.json"
        release_ts = datetime(2026, 12, 15, 13, 30, 0, tzinfo=TZ_UTC)
        biquote_payload = [
            {
                "id": "a:1",
                "time": "2026-12-15T13:30:00Z",
                "countryCode": "US",
                "currency": "USD",
                "name": "Core PPI m/m",
                "importance": "medium",
                "unit": "percent",
                "multiplier": "none",
                "actual": 0.4,
                "forecast": 0.3,
                "previous": 0.3,
                "revisedPrevious": 0,
            },
            {
                "id": "a:2",
                "time": "2026-12-15T13:30:00Z",
                "countryCode": "US",
                "currency": "USD",
                "name": "PPI m/m",
                "importance": "high",
                "unit": "percent",
                "multiplier": "none",
                "actual": 0.6,
                "forecast": 0.3,
                "previous": 0.3,
                "revisedPrevious": None,
            },
        ]
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = biquote_payload
        mock_session.get.return_value = mock_resp

        provider = BiquoteProvider(cache_file, session=mock_session)
        schedule = provider.fetch_schedule(force_refresh=True)

        # allow_past_fallback=False mencegah auto-poll memproses berita basi 2 hari yang lalu
        _, _, stale_ts = extract_prefill_for_bundle(
            RELEASE_BUNDLES["PPI_BUNDLE"],
            schedule,
            reference_utc=release_ts + timedelta(days=2),
            allow_past_fallback=False,
            past_grace_minutes=10,
        )
        assert stale_ts is None

        readings = provider.fetch_live_actuals(RELEASE_BUNDLES["PPI_BUNDLE"], release_ts)
        assert "CORE_PPI_MOM" in readings and "HEADLINE_PPI_MOM" in readings
        assert readings["CORE_PPI_MOM"].old_previous == Decimal("0.3")
        assert readings["CORE_PPI_MOM"].revised_previous == Decimal("0")

        scored = evaluate_release("PPI_BUNDLE", readings, run_mode=RunMode.AUTO_POLL)
        assert scored.revision_z_score == Decimal("-1.5")
        assert scored.revision_contribution == Decimal("-0.225")
        assert any("PERINGATAN: REVISI BESAR BERLAWANAN ARAH" in w for w in scored.warnings)


# ==============================================================================
# 12. Pengujian Refactor Baru (7 Skenario Wajib + Guardrail & Dynamic Bypass)
# ==============================================================================
def test_valid_signal_never_labeled_insignificant_in_asymmetric_regimes() -> None:
    """Test 1: +0.47 (HAWKISH_FED) & -0.47 (DOVISH_FED) -> VALID + SEDANG, bukan TIDAK SIGNIFIKAN."""
    # Core PPI: (0.294 - 0.20) / 0.20 = +0.47 eksak
    hawkish_res = evaluate_release(
        "PPI_BUNDLE",
        {"CORE_PPI_MOM": IndicatorReading("CORE_PPI_MOM", Decimal("0.294"), Decimal("0.20"))},
        market_regime=MarketRegime.HAWKISH_FED,
    )
    assert hawkish_res.final_composite == Decimal("0.47")
    assert hawkish_res.signal_bias == SignalBias.BEARISH
    assert hawkish_res.magnitude == MagnitudeTier.MODERATE
    assert hawkish_res.magnitude.label_id == "SEDANG"

    # Core PPI: (0.106 - 0.20) / 0.20 = -0.47 eksak
    dovish_res = evaluate_release(
        "PPI_BUNDLE",
        {"CORE_PPI_MOM": IndicatorReading("CORE_PPI_MOM", Decimal("0.106"), Decimal("0.20"))},
        market_regime=MarketRegime.DOVISH_FED,
    )
    assert dovish_res.final_composite == Decimal("-0.47")
    assert dovish_res.signal_bias == SignalBias.BULLISH
    assert dovish_res.magnitude == MagnitudeTier.MODERATE
    assert dovish_res.magnitude.label_id == "SEDANG"

    # Zona netral / TIDAK ENTRY (+0.65 pada GEOPOLITICAL_RISK) -> selalu TIDAK SIGNIFIKAN
    neutral_geo = evaluate_release(
        "PPI_BUNDLE",
        {"CORE_PPI_MOM": IndicatorReading("CORE_PPI_MOM", Decimal("0.33"), Decimal("0.20"))},
        market_regime=MarketRegime.GEOPOLITICAL_RISK,
    )
    assert neutral_geo.signal_bias == SignalBias.NO_TRADE
    assert neutral_geo.magnitude == MagnitudeTier.INSIGNIFICANT


def test_xau_relevance_filter_qualitative_fomc_crude_and_chicago_pmi() -> None:
    """Test 2: FOMC lolos TINGGI (KUALITATIF), Crude Oil -> IGNORED, Chicago PMI -> SEDANG."""
    fomc_cat, fomc_lbl, fomc_pkg = classify_xau_event("FOMC Meeting Minutes", "USD", "High", None)
    assert fomc_cat == EventCategory.QUALITATIVE_HIGH
    assert fomc_lbl == "TINGGI (KUALITATIF)"
    assert fomc_pkg == "FOMC_FED"

    powell_cat, powell_lbl, _ = classify_xau_event("Fed Chair Powell Speaks", "USD", "Medium", None)
    assert powell_cat == EventCategory.QUALITATIVE_HIGH
    assert powell_lbl == "TINGGI (KUALITATIF)"

    crude_cat, crude_lbl, _ = classify_xau_event("EIA Crude Oil Stocks Change", "USD", "High", None)
    assert crude_cat == EventCategory.IGNORED
    assert crude_lbl == "RENDAH"

    chicago_cat, chicago_lbl, _ = classify_xau_event("MNI Chicago Business Barometer", "USD", "High", None)
    assert chicago_cat == EventCategory.SECONDARY_MACRO
    assert chicago_lbl == "SEDANG"

    # Pastikan FOMC tanpa forecast/actual tetap lolos parsing BiquoteProvider
    with tempfile.TemporaryDirectory() as tmp_dir:
        provider = BiquoteProvider(Path(tmp_dir) / "bq.json")
        events, _ = provider._parse_rows(
            [
                {
                    "id": "q1",
                    "time": "2026-12-30T19:00:00Z",
                    "countryCode": "US",
                    "currency": "USD",
                    "name": "FOMC Meeting Minutes",
                    "importance": "medium",
                    "type": "event",
                    "actual": None,
                    "forecast": None,
                    "previous": None,
                },
                {
                    "id": "c1",
                    "time": "2026-12-30T15:30:00Z",
                    "countryCode": "US",
                    "currency": "USD",
                    "name": "EIA Crude Oil Stocks Change",
                    "importance": "high",
                    "type": "indicator",
                },
                {
                    "id": "p1",
                    "time": "2026-12-30T14:45:00Z",
                    "countryCode": "US",
                    "currency": "USD",
                    "name": "Chicago PMI",
                    "importance": "high",
                    "type": "indicator",
                },
            ]
        )
        by_name = {e.title: e for e in events}
        assert "FOMC Meeting Minutes" in by_name
        assert by_name["FOMC Meeting Minutes"].category == EventCategory.QUALITATIVE_HIGH
        assert by_name["FOMC Meeting Minutes"].xau_impact_label == "TINGGI (KUALITATIF)"
        assert by_name["FOMC Meeting Minutes"].bundle_key == "FOMC_FED"
        assert by_name["EIA Crude Oil Stocks Change"].category == EventCategory.IGNORED
        assert by_name["Chicago PMI"].category == EventCategory.SECONDARY_MACRO
        assert by_name["Chicago PMI"].xau_impact_label == "SEDANG"


def test_cross_enrichment_biquote_and_forexfactory_and_dynamic_bypass() -> None:
    """Test 3: Backfill Fcst/Prev yang None tanpa menimpa data valid Biquote + merge FOMC/Holiday."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        bq_provider = BiquoteProvider(tmp / "bq.json")
        ff_provider = ForexFactoryProvider(tmp / "ff.json")
        ref_utc = datetime(2026, 12, 30, 12, 0, 0, tzinfo=TZ_UTC)

        # Biquote: Claims tidak punya Fcst/Prev; Core PPI punya Fcst=0.0 (valid!)
        bq_events, bq_hols = bq_provider._parse_rows(
            [
                {
                    "id": "bq-claims",
                    "time": "2026-12-31T13:30:00Z",
                    "countryCode": "US",
                    "currency": "USD",
                    "name": "Initial Jobless Claims",
                    "importance": "high",
                    "unit": "none",
                    "multiplier": "thousands",
                    "actual": None,
                    "forecast": None,
                    "previous": None,
                },
                {
                    "id": "bq-ppi",
                    "time": "2026-12-31T13:30:00Z",
                    "countryCode": "US",
                    "currency": "USD",
                    "name": "Core PPI m/m",
                    "importance": "medium",
                    "unit": "percent",
                    "multiplier": "none",
                    "actual": None,
                    "forecast": 0.0,
                    "previous": 0.3,
                },
            ]
        )
        # ForexFactory: punya Fcst/Prev Claims, Core PPI berbeda (JANGAN timpa 0.0 Biquote!), FOMC, & Bank Holiday
        ff_events, ff_hols = ff_provider._parse_ff_events(
            [
                {
                    "title": "Unemployment Claims",
                    "country": "USD",
                    "date": "2026-12-31T08:30:00-05:00",
                    "impact": "High",
                    "forecast": "220K",
                    "previous": "214K",
                },
                {
                    "title": "Core PPI m/m",
                    "country": "USD",
                    "date": "2026-12-31T08:30:00-05:00",
                    "impact": "High",
                    "forecast": "0.5%",
                    "previous": "0.9%",
                },
                {
                    "title": "FOMC Meeting Minutes",
                    "country": "USD",
                    "date": "2026-12-30T14:00:00-05:00",
                    "impact": "High",
                    "forecast": "",
                    "previous": "",
                },
                {
                    "title": "Bank Holiday",
                    "country": "USD",
                    "date": "2026-12-31T00:00:00-05:00",
                    "impact": "Holiday",
                },
            ]
        )

        from models import ScheduleFetchResult
        from data_fetcher import group_events_by_timestamp

        primary = ScheduleFetchResult(
            provider="biquote",
            events=bq_events,
            groups=group_events_by_timestamp(bq_events),
            from_cache=False,
            is_stale_cache=False,
            fetched_at_utc=ref_utc,
            bank_holidays=bq_hols,
        )
        ff_sched = ScheduleFetchResult(
            provider="forexfactory",
            events=ff_events,
            groups=group_events_by_timestamp(ff_events),
            from_cache=True,
            is_stale_cache=False,
            fetched_at_utc=ref_utc,
            bank_holidays=ff_hols,
        )

        enriched = enrich_schedule_with_forexfactory(primary, ff_sched, reference_utc=ref_utc)
        by_title = {e.title: e for e in enriched.events}

        # Claims ter-backfill dari ForexFactory
        assert by_title["Initial Jobless Claims"].forecast == Decimal("220")
        assert by_title["Initial Jobless Claims"].previous == Decimal("214")
        assert by_title["Initial Jobless Claims"].enriched_from == "forexfactory"

        # Data valid Biquote (0.0% & 0.3%) TIDAK ditimpa oleh 0.5% / 0.9% dari FF!
        assert by_title["Core PPI m/m"].forecast == Decimal("0")
        assert by_title["Core PPI m/m"].previous == Decimal("0.3")

        # Event kualitatif FOMC & Bank Holiday ter-merge dari FF + memicu THIN_LIQUIDITY
        assert "FOMC Meeting Minutes" in by_title
        assert by_title["FOMC Meeting Minutes"].category == EventCategory.QUALITATIVE_HIGH
        assert enriched.suggest_thin_liquidity is True
        assert enriched.thin_liquidity_alert is not None

        # Uji Dynamic Cache Bypass: T-20 menit (lolos cooldown 90 detik) -> bypass True;
        # T-20 menit (baru fetch 20 detik lalu) -> rate-limit guard -> bypass False
        upcoming_time = datetime(2026, 12, 31, 13, 10, 0, tzinfo=TZ_UTC)
        assert should_bypass_schedule_cache(
            enriched.events,
            upcoming_time - timedelta(seconds=90),
            current_utc=upcoming_time,
        ) is True
        assert should_bypass_schedule_cache(
            enriched.events,
            upcoming_time - timedelta(seconds=20),
            current_utc=upcoming_time,
        ) is False


def test_sensitive_bundle_nfp_extreme_opposing_revision_hard_conflict() -> None:
    """Test 4: Revisi NFP ekstrem berlawanan (Z_rev = -1.60 vs Primary = +0.80) -> Konflik Keras 3."""
    # NFP Actual 232K vs Fcst 180K -> (232 - 180)/65 = +0.80 (bobot 1.00 jika hanya NFP aktif)
    # Revisi: Old 200K -> Revised 96K -> (96 - 200)/65 = -104/65 = -1.60
    # Koefisien NFP = 0.25 -> Rev_Contribution = 0.25 * (-1.60) = -0.40
    res = evaluate_release(
        "NFP_BUNDLE",
        {
            "NFP": IndicatorReading(
                "NFP",
                actual=Decimal("232"),
                forecast=Decimal("180"),
                old_previous=Decimal("200"),
                revised_previous=Decimal("96"),
            )
        },
        market_regime=MarketRegime.NORMAL,
    )
    assert res.primary_composite == Decimal("0.8")
    assert res.revision_z_score == Decimal("-1.6")
    assert res.revision_contribution == Decimal("-0.40")
    assert res.has_hard_conflict is True
    assert res.signal_bias == SignalBias.CONFLICT
    assert any("KONFLIK REVISI EKSTREM" in reason for reason in res.conflict_reasons)

    # Uji batas clip +/-1.00 pada Retail Sales (paket sensitif revisi 0.25)
    # Old 0.5% -> Revised 2.25% -> delta +1.75 / 0.35 = +5.00 -> 0.25*5.00 = 1.25 -> clipped +1.00
    retail_res = evaluate_release(
        "RETAIL_SALES_BUNDLE",
        {
            "CORE_RETAIL_SALES_MOM": IndicatorReading(
                "CORE_RETAIL_SALES_MOM",
                actual=Decimal("0.70"),
                forecast=Decimal("0.35"),
                old_previous=Decimal("0.50"),
                revised_previous=Decimal("2.25"),
            )
        },
    )
    assert retail_res.revision_contribution == Decimal("1.00")


def test_cpi_recalibration_pce_yoy_and_defensive_multiplier_guardrail() -> None:
    """Test 5: Kalibrasi CPI (0.58/0.18/0.14/0.10), PCE YoY, & guardrail pengali defensif."""
    # 5a. CPI Core MoM panas (Z=+2.0) + Headline MoM sedikit negatif (Z=-0.50, bobot 0.18 < 0.20)
    #     -> TIDAK memicu blokir palsu (tetap BEARISH VALID)
    cpi_ok = evaluate_release(
        "CPI_BUNDLE",
        {
            "CORE_CPI_MOM": IndicatorReading("CORE_CPI_MOM", Decimal("0.5"), Decimal("0.3")),
            "HEADLINE_CPI_MOM": IndicatorReading("HEADLINE_CPI_MOM", Decimal("0.25"), Decimal("0.3")),
            "CORE_CPI_YOY": IndicatorReading("CORE_CPI_YOY", Decimal("3.2"), Decimal("3.2")),
            "HEADLINE_CPI_YOY": IndicatorReading("HEADLINE_CPI_YOY", Decimal("3.0"), Decimal("3.0")),
        },
    )
    assert cpi_ok.has_hard_conflict is False
    assert cpi_ok.signal_bias == SignalBias.BEARISH

    # 5b. Headline CPI MoM ekstrem berlawanan (Z=-1.60) -> tetap terblokir Konflik Keras 2
    cpi_extreme = evaluate_release(
        "CPI_BUNDLE",
        {
            "CORE_CPI_MOM": IndicatorReading("CORE_CPI_MOM", Decimal("0.5"), Decimal("0.3")),
            "HEADLINE_CPI_MOM": IndicatorReading("HEADLINE_CPI_MOM", Decimal("0.14"), Decimal("0.3")),
            "CORE_CPI_YOY": IndicatorReading("CORE_CPI_YOY", Decimal("3.2"), Decimal("3.2")),
            "HEADLINE_CPI_YOY": IndicatorReading("HEADLINE_CPI_YOY", Decimal("3.0"), Decimal("3.0")),
        },
    )
    assert cpi_extreme.has_hard_conflict is True
    assert cpi_extreme.signal_bias == SignalBias.CONFLICT

    # 5c. PCE_BUNDLE dengan YoY lengkap (0.55/0.20/0.15/0.10) + zero dilution jika hanya MoM
    pce_full = evaluate_release(
        "PCE_BUNDLE",
        {
            "CORE_PCE_MOM": IndicatorReading("CORE_PCE_MOM", Decimal("0.4"), Decimal("0.3")),
            "HEADLINE_PCE_MOM": IndicatorReading("HEADLINE_PCE_MOM", Decimal("0.4"), Decimal("0.3")),
            "CORE_PCE_YOY": IndicatorReading("CORE_PCE_YOY", Decimal("2.9"), Decimal("2.8")),
            "HEADLINE_PCE_YOY": IndicatorReading("HEADLINE_PCE_YOY", Decimal("2.6"), Decimal("2.5")),
        },
    )
    assert pce_full.primary_composite == Decimal("1.00")
    assert pce_full.signal_bias == SignalBias.BEARISH

    pce_mom_only = evaluate_release(
        "PCE_BUNDLE",
        {
            "CORE_PCE_MOM": IndicatorReading("CORE_PCE_MOM", Decimal("0.4"), Decimal("0.3")),
            "HEADLINE_PCE_MOM": IndicatorReading("HEADLINE_PCE_MOM", Decimal("0.4"), Decimal("0.3")),
        },
    )
    assert pce_mom_only.primary_composite == Decimal("1.0")

    # 5d. Guardrail Double-Counting: GEOPOLITICAL_RISK + M=1.50 dibatasi ke 1.00x secara default
    guarded = evaluate_release(
        "PPI_BUNDLE",
        {"CORE_PPI_MOM": IndicatorReading("CORE_PPI_MOM", Decimal("0.33"), Decimal("0.20"))},
        market_regime=MarketRegime.GEOPOLITICAL_RISK,
        macro_multiplier=Decimal("1.50"),
        force_multiplier=False,
    )
    assert guarded.macro_multiplier == Decimal("1.00")
    assert guarded.final_composite == Decimal("0.65")
    assert guarded.signal_bias == SignalBias.NO_TRADE
    assert any("PERINGATAN PENGALI DEFENSIF" in w for w in guarded.warnings)

    # Dengan force_multiplier=True: tetap pakai 1.50x (+0.975 -> BEARISH) + peringatan tegas
    forced = evaluate_release(
        "PPI_BUNDLE",
        {"CORE_PPI_MOM": IndicatorReading("CORE_PPI_MOM", Decimal("0.33"), Decimal("0.20"))},
        market_regime=MarketRegime.GEOPOLITICAL_RISK,
        macro_multiplier=Decimal("1.50"),
        force_multiplier=True,
    )
    assert forced.macro_multiplier == Decimal("1.50")
    assert forced.final_composite == Decimal("0.975")
    assert forced.signal_bias == SignalBias.BEARISH
    assert any("PERINGATAN PENGALI DEFENSIF" in w for w in forced.warnings)


def test_thin_liquidity_regime_and_bank_holiday_auto_detection() -> None:
    """Test 6: THIN_LIQUIDITY dari Bank Holiday (>=2 EUR/GBP/JPY atau USD); +0.85 NO_TRADE, +0.95 BEARISH."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        ff = ForexFactoryProvider(Path(tmp_dir) / "ff.json")
        ref_utc = datetime(2026, 12, 31, 12, 0, 0, tzinfo=TZ_UTC)

        # >= 2 mata uang utama non-USD (EUR + JPY) libur pada H+1 (2027-01-01) -> memicu THIN_LIQUIDITY
        _, holidays = ff._parse_ff_events(
            [
                {"title": "Bank Holiday", "country": "EUR", "date": "2027-01-01T00:00:00-05:00", "impact": "Holiday"},
                {"title": "Bank Holiday", "country": "JPY", "date": "2027-01-01T00:00:00-05:00", "impact": "Holiday"},
            ]
        )
        suggest, alert = detect_thin_liquidity_from_holidays(holidays, reference_utc=ref_utc)
        assert suggest is True
        assert alert is not None and "THIN_LIQUIDITY" in alert

        # Hanya 1 mata uang non-USD (JPY saja) -> tidak memicu
        _, single_hol = ff._parse_ff_events(
            [{"title": "Bank Holiday", "country": "JPY", "date": "2027-01-01T00:00:00-05:00", "impact": "Holiday"}]
        )
        suggest_single, _ = detect_thin_liquidity_from_holidays(single_hol, reference_utc=ref_utc)
        assert suggest_single is False

    # Evaluasi ambang +/-0.90 pada THIN_LIQUIDITY
    # Core PPI: (0.37 - 0.20) / 0.20 = +0.85 -> TIDAK ENTRY & TIDAK SIGNIFIKAN
    res_85 = evaluate_release(
        "PPI_BUNDLE",
        {"CORE_PPI_MOM": IndicatorReading("CORE_PPI_MOM", Decimal("0.37"), Decimal("0.20"))},
        market_regime=MarketRegime.THIN_LIQUIDITY,
    )
    assert res_85.final_composite == Decimal("0.85")
    assert res_85.signal_bias == SignalBias.NO_TRADE
    assert res_85.magnitude == MagnitudeTier.INSIGNIFICANT

    # Core PPI: (0.39 - 0.20) / 0.20 = +0.95 -> BEARISH VALID & SEDANG
    res_95 = evaluate_release(
        "PPI_BUNDLE",
        {"CORE_PPI_MOM": IndicatorReading("CORE_PPI_MOM", Decimal("0.39"), Decimal("0.20"))},
        market_regime=MarketRegime.THIN_LIQUIDITY,
    )
    assert res_95.final_composite == Decimal("0.95")
    assert res_95.signal_bias == SignalBias.BEARISH
    assert res_95.magnitude == MagnitudeTier.MODERATE


def test_cross_bundle_conflict_detection_for_concurrent_releases() -> None:
    """Test 7: Konflik lintas-paket saat rilis [SERENTAK] (GDP panas vs Jobless Claims lemah)."""
    # GDP q/q panas: (3.3 - 3.0) / 0.30 = +1.00 (BEARISH XAUUSD)
    gdp_res = evaluate_release(
        "GDP_QOQ_RELEASE",
        {"GDP_QOQ": IndicatorReading("GDP_QOQ", Decimal("3.3"), Decimal("3.0"))},
    )
    # Initial Jobless Claims naik tajam (polaritas -1): -(233 - 215) / 12 = -1.50 (BULLISH XAUUSD)
    claims_res = evaluate_release(
        "INITIAL_JOBLESS_CLAIMS_RELEASE",
        {"INITIAL_JOBLESS_CLAIMS": IndicatorReading("INITIAL_JOBLESS_CLAIMS", Decimal("233"), Decimal("215"))},
    )

    cross_eval = evaluate_cross_bundle_conflict([gdp_res, claims_res])
    assert cross_eval.has_cross_conflict is True
    assert cross_eval.status == CrossBundleStatus.CROSS_CONFLICT
    assert cross_eval.status.value == "KONFLIK LINTAS-PAKET (TUNGGU 15 MENIT)"
    assert cross_eval.conflict_summary is not None

    tg_html = build_cross_bundle_telegram_html(cross_eval)
    assert "KONFLIK LINTAS-PAKET (TUNGGU 15 MENIT)" in tg_html
    assert "[ ] Arah DXY Terkonfirmasi" in tg_html

    # Kasus searah (GDP panas + Claims turun kuat -> sama-sama BEARISH) -> ALIGNED
    claims_strong = evaluate_release(
        "INITIAL_JOBLESS_CLAIMS_RELEASE",
        {"INITIAL_JOBLESS_CLAIMS": IndicatorReading("INITIAL_JOBLESS_CLAIMS", Decimal("203"), Decimal("215"))},
    )
    aligned_eval = evaluate_cross_bundle_conflict([gdp_res, claims_strong])
    assert aligned_eval.has_cross_conflict is False
    assert aligned_eval.status == CrossBundleStatus.ALIGNED


# ==============================================================================
# 13. Pengujian Phase 2 & 3: Radar Non-USD, FastAPI Endpoints, PIN & Vercel /tmp
# ==============================================================================
def test_non_usd_radar_currency_mapping_and_filters() -> None:
    """Test 9: Pemetaan pair & efek XAUUSD untuk 7 mata uang Non-USD + filter dampak."""
    expected_currencies = {"EUR", "GBP", "JPY", "CNY", "AUD", "CAD", "CHF"}
    assert set(NON_USD_RADAR_CURRENCIES.keys()) == expected_currencies
    assert "EURUSD" in NON_USD_RADAR_CURRENCIES["EUR"].affected_pairs
    assert "57,6%" in NON_USD_RADAR_CURRENCIES["EUR"].xauusd_indirect_effect
    assert "XAUUSD" in NON_USD_RADAR_CURRENCIES["CNY"].affected_pairs
    assert "GBPUSD" in NON_USD_RADAR_CURRENCIES["GBP"].affected_pairs
    assert "USDJPY" in NON_USD_RADAR_CURRENCIES["JPY"].affected_pairs

    sample_ff_rows = [
        {
            "title": "ECB Interest Rate Decision",
            "country": "EUR",
            "date": "2026-12-30T08:15:00-05:00",
            "impact": "High",
            "forecast": "2.75%",
            "previous": "3.00%",
        },
        {
            "title": "German Retail Sales m/m",
            "country": "EUR",
            "date": "2026-12-30T02:00:00-05:00",
            "impact": "Medium",
            "forecast": "0.4%",
            "previous": "0.1%",
        },
        {
            "title": "China Manufacturing PMI",
            "country": "CNY",
            "date": "2026-12-30T20:30:00-05:00",
            "impact": "High",
            "forecast": "50.3",
            "previous": "50.1",
        },
        {
            "title": "Core CPI m/m",
            "country": "USD",
            "date": "2026-12-30T08:30:00-05:00",
            "impact": "High",
            "forecast": "0.3%",
            "previous": "0.3%",
        },
        {
            "title": "Bank Holiday",
            "country": "JPY",
            "date": "2026-12-31T00:00:00-05:00",
            "impact": "Holiday",
        },
    ]

    # Default: hanya High & hanya Non-USD (USD & Holiday otomatis tersaring keluar)
    high_only = parse_non_usd_radar_events(sample_ff_rows, include_medium=False, currency="ALL")
    assert len(high_only) == 2
    assert {e.currency for e in high_only} == {"EUR", "CNY"}
    eur_evt = next(e for e in high_only if e.currency == "EUR")
    assert eur_evt.impact_label_id == "TINGGI"
    assert "EURJPY" in eur_evt.affected_pairs

    # Sertakan Medium + filter EUR saja
    eur_with_med = parse_non_usd_radar_events(sample_ff_rows, include_medium=True, currency="EUR")
    assert len(eur_with_med) == 2
    assert {e.impact_label_id for e in eur_with_med} == {"TINGGI", "SEDANG"}


def test_fastapi_endpoints_and_pin_enforcement() -> None:
    """Test 10: Endpoint FastAPI (/health, /bundles, /score, /radar, /export-csv, /notify + PIN)."""
    client = TestClient(fastapi_app)

    # 1. GET /api/health
    health_resp = client.get("/api/health", params={"check_schedule": "false"})
    assert health_resp.status_code == 200
    health_data = health_resp.json()
    assert health_data["status"] == "ok"
    assert "WIB" in health_data["server_time_wib"]
    assert ("EST" in health_data["server_time_et"]) or ("EDT" in health_data["server_time_et"])

    # 2. GET /api/bundles
    bundles_resp = client.get("/api/bundles")
    assert bundles_resp.status_code == 200
    bundles_data = bundles_resp.json()
    assert len(bundles_data["bundles"]) == 9
    assert len(bundles_data["indicators"]) == len(INDICATORS) == 19
    ind_keys = {i["key"] for i in bundles_data["indicators"]}
    assert "CORE_PCE_YOY" in ind_keys and "HEADLINE_PCE_YOY" in ind_keys
    regime_keys = {r["key"] for r in bundles_data["regimes"]}
    assert "THIN_LIQUIDITY" in regime_keys
    assert len(bundles_data["journal_columns"]) == 19

    # 3. POST /api/score (format Indonesia 0,3% vs 0,2% -> eksak +0.50 BEARISH)
    score_resp = client.post(
        "/api/score",
        json={
            "bundle_key": "PPI_BUNDLE",
            "readings": {
                "CORE_PPI_MOM": {"actual": "0,3%", "forecast": "0,2%", "old_previous": "0,2%"},
            },
            "market_regime": "NORMAL",
            "macro_multiplier": "1,0",
            "dry_run": False,
        },
    )
    assert score_resp.status_code == 200
    score_data = score_resp.json()
    primary = score_data["primary_result"]
    assert primary["final_composite"] == "0.5000"
    assert primary["signal_key"] == "BEARISH"
    assert primary["magnitude_label"] == "SEDANG"
    assert set(primary["journal_row"].keys()) == set(JOURNAL_COLUMNS)

    # 4. POST /api/score [SERENTAK] konflik lintas-paket (GDP panas vs Claims lemah)
    serentak_resp = client.post(
        "/api/score",
        json={
            "bundles": [
                {
                    "bundle_key": "GDP_QOQ_RELEASE",
                    "readings": {"GDP_QOQ": {"actual": "3.3%", "forecast": "3.0%"}},
                },
                {
                    "bundle_key": "INITIAL_JOBLESS_CLAIMS_RELEASE",
                    "readings": {"INITIAL_JOBLESS_CLAIMS": {"actual": "233K", "forecast": "215K"}},
                },
            ],
            "market_regime": "NORMAL",
            "macro_multiplier": "1.0",
        },
    )
    assert serentak_resp.status_code == 200
    serentak_data = serentak_resp.json()
    assert serentak_data["is_simultaneous"] is True
    assert serentak_data["cross_bundle"]["has_cross_conflict"] is True
    assert serentak_data["cross_bundle"]["status"] == "KONFLIK LINTAS-PAKET (TUNGGU 15 MENIT)"

    # 5. POST /api/score pengaman typo batas wajar (422 -> konfirmasi allow_implausible=True)
    typo_resp = client.post(
        "/api/score",
        json={
            "bundle_key": "CPI_BUNDLE",
            "readings": {"CORE_CPI_MOM": {"actual": "25%", "forecast": "0.3%"}},
            "allow_implausible": False,
        },
    )
    assert typo_resp.status_code == 422
    assert typo_resp.json()["detail"]["code"] == "PLAUSIBILITY_CONFIRMATION_REQUIRED"

    typo_confirmed = client.post(
        "/api/score",
        json={
            "bundle_key": "CPI_BUNDLE",
            "readings": {"CORE_CPI_MOM": {"actual": "25%", "forecast": "0.3%"}},
            "allow_implausible": True,
        },
    )
    assert typo_confirmed.status_code == 200
    assert typo_confirmed.json()["primary_result"]["final_composite"] == "5.0000"

    # 6. GET /api/schedule/radar (gunakan feed mocked agar deterministik tanpa jaringan)
    mock_radar_rows = [
        {
            "title": "BOJ Policy Rate",
            "country": "JPY",
            "date": "2026-12-30T03:00:00Z",
            "impact": "High",
            "forecast": "0.50%",
            "previous": "0.25%",
        }
    ]
    with patch.object(
        ForexFactoryProvider,
        "fetch_raw_events",
        return_value=(mock_radar_rows, True, False, datetime(2026, 12, 30, 0, 0, tzinfo=TZ_UTC), ()),
    ):
        radar_resp = client.get("/api/schedule/radar", params={"currency": "JPY"})
        assert radar_resp.status_code == 200
        radar_json = radar_resp.json()
        assert len(radar_json["events"]) == 1
        assert radar_json["events"][0]["currency"] == "JPY"
        assert "USDJPY" in radar_json["events"][0]["affected_pairs"]

    bad_curr = client.get("/api/schedule/radar", params={"currency": "XYZ"})
    assert bad_curr.status_code == 400

    # 7. POST /api/journal/export-csv -> utf-8-sig BOM & 19 kolom presisi
    export_resp = client.post(
        "/api/journal/export-csv",
        json={"rows": [primary["journal_row"]]},
    )
    assert export_resp.status_code == 200
    assert export_resp.content.startswith(b"\xef\xbb\xbf")
    decoded_csv = export_resp.content.decode("utf-8-sig")
    parsed_rows = list(csv.DictReader(io.StringIO(decoded_csv)))
    assert len(parsed_rows) == 1
    assert tuple(parsed_rows[0].keys()) == JOURNAL_COLUMNS
    assert parsed_rows[0]["Final_Composite"] == "0.5000"

    # 8. POST /api/notify/telegram + penegakan APP_ACCESS_PIN & dry_run
    notify_payload = {
        "mode": "score",
        "bundle_key": "PPI_BUNDLE",
        "readings": {"CORE_PPI_MOM": {"actual": "0.3%", "forecast": "0.2%"}},
        "dry_run": True,
    }
    with patch.dict(os.environ, {"APP_ACCESS_PIN": "939393"}):
        no_pin = client.post("/api/notify/telegram", json=notify_payload)
        assert no_pin.status_code == 401

        wrong_pin = client.post(
            "/api/notify/telegram",
            json=notify_payload,
            headers={"X-Access-Pin": "000000"},
        )
        assert wrong_pin.status_code == 401

        valid_dry = client.post(
            "/api/notify/telegram",
            json=notify_payload,
            headers={"X-Access-Pin": "939393"},
        )
        assert valid_dry.status_code == 200
        assert valid_dry.json()["dry_run"] is True
        assert valid_dry.json()["sent"] is False

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200
        mock_post_resp.json.return_value = {"ok": True}
        with patch.dict(
            os.environ,
            {
                "APP_ACCESS_PIN": "939393",
                "TELEGRAM_BOT_TOKEN": "111222333:TEST_SECRET_TOKEN_XYZ",
                "TELEGRAM_CHAT_ID": "999888777",
                "TELEGRAM_ENABLED": "true",
            },
        ), patch("requests.Session.post", return_value=mock_post_resp):
            live_payload = {**notify_payload, "dry_run": False}
            live_ok = client.post(
                "/api/notify/telegram",
                json=live_payload,
                headers={"X-Access-Pin": "939393"},
            )
            assert live_ok.status_code == 200
            assert live_ok.json()["sent"] is True
            assert "TEST_SECRET_TOKEN_XYZ" not in json.dumps(live_ok.json())

    # 9. Frontend statis index.html tersaji di /
    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert "Analisis Berita Ekonomi XAUUSD" in root_resp.text


def test_vercel_readonly_filesystem_tmp_cache_and_memory_fallback() -> None:
    """Test 11: Simulasi VERCEL=1 memetakan cache ke /tmp/xauusd_cache & tahan read-only FS."""
    clear_memory_cache()
    with patch.dict(os.environ, {"VERCEL": "1"}):
        settings = load_settings(base_dir=Path("/nonexistent_readonly_project"))
        expected_root = Path(tempfile.gettempdir()) / "xauusd_cache"
        assert settings.is_vercel is True
        assert settings.cache_dir == expected_root / "cache"
        assert settings.state_dir == expected_root / "state"
        assert settings.logs_dir == expected_root / "logs"

        # Simulasikan disk write gagal (OSError: Read-only file system) -> fallback ke in-memory cache
        sample_ff = [
            {
                "title": "BOE Interest Rate Decision",
                "country": "GBP",
                "date": "2026-12-30T12:00:00Z",
                "impact": "High",
                "forecast": "4.50%",
                "previous": "4.75%",
            }
        ]
        mock_session = MagicMock()
        mock_http = MagicMock()
        mock_http.status_code = 200
        mock_http.json.return_value = sample_ff
        mock_session.get.return_value = mock_http

        readonly_cache_path = expected_root / "cache" / "ro_ff_test.json"
        provider = ForexFactoryProvider(readonly_cache_path, session=mock_session)
        ref_time = datetime(2026, 12, 30, 10, 0, 0, tzinfo=TZ_UTC)

        with patch("data_fetcher.atomic_write_json", side_effect=OSError("Read-only file system")):
            radar_first = fetch_non_usd_radar(
                settings,
                currency="GBP",
                force_refresh=True,
                reference_utc=ref_time,
                ff_provider=provider,
            )
            assert len(radar_first.events) == 1
            assert radar_first.from_cache is False

            # Panggilan kedua dalam jendela TTL memakai in-memory cache (tanpa hit HTTP ulang)
            radar_second = fetch_non_usd_radar(
                settings,
                currency="GBP",
                force_refresh=False,
                reference_utc=ref_time + timedelta(minutes=5),
                ff_provider=provider,
            )
            assert len(radar_second.events) == 1
            assert radar_second.from_cache is True
            assert mock_session.get.call_count == 1

    clear_memory_cache()


# ==============================================================================
# 14. Pengujian 4-Pillar Workstation, Peta Ambang Pra-Rilis, Confluence & Holiday
# ==============================================================================
def test_calculate_trigger_thresholds_exact_decimal_across_all_regimes() -> None:
    """Verifikasi exact Decimal Peta Ambang untuk polaritas +1 & -1 pada seluruh 5 regime."""
    from config import REGIME_RULES

    cases = [
        (
            "NFP_BUNDLE",
            {
                "NFP": Decimal("180"),
                "UNEMPLOYMENT_RATE": Decimal("4.1"),
                "AVG_HOURLY_EARNINGS_MOM": Decimal("0.3"),
            },
            "NFP",
            1,
        ),
        (
            "CPI_BUNDLE",
            {
                "CORE_CPI_MOM": Decimal("0.3"),
                "HEADLINE_CPI_MOM": Decimal("0.2"),
                "CORE_CPI_YOY": Decimal("3.1"),
                "HEADLINE_CPI_YOY": Decimal("2.8"),
            },
            "CORE_CPI_MOM",
            1,
        ),
        (
            "INITIAL_JOBLESS_CLAIMS_RELEASE",
            {"INITIAL_JOBLESS_CLAIMS": Decimal("215")},
            "INITIAL_JOBLESS_CLAIMS",
            -1,
        ),
    ]

    for bundle_key, forecasts, anchor_key, expected_polarity in cases:
        for regime in MarketRegime:
            rule = REGIME_RULES[regime]
            tmap = calculate_trigger_thresholds(
                bundle_key,
                forecasts,
                regime=regime,
                multiplier=Decimal("1.0"),
            )
            assert tmap.anchor_indicator_key == anchor_key
            assert tmap.anchor_polarity == expected_polarity

            if expected_polarity > 0:
                assert tmap.sell_operator == ">="
                assert tmap.buy_operator == "<="
                assert tmap.sell_trigger_actual > forecasts[anchor_key]
                assert tmap.buy_trigger_actual < forecasts[anchor_key]
            else:
                # Polaritas negatif (Claims): angka naik -> BUY XAUUSD, angka turun -> SELL XAUUSD
                assert tmap.buy_operator == ">="
                assert tmap.sell_operator == "<="
                assert tmap.buy_trigger_actual > forecasts[anchor_key]
                assert tmap.sell_trigger_actual < forecasts[anchor_key]

            # Masukkan balik sell_trigger_actual ke evaluate_release -> wajib tembus tepat cutoff SELL
            sell_readings = {
                k: IndicatorReading(
                    k,
                    actual=tmap.sell_trigger_actual if k == anchor_key else fcst,
                    forecast=fcst,
                )
                for k, fcst in forecasts.items()
            }
            sell_res = evaluate_release(
                bundle_key, sell_readings, market_regime=regime, macro_multiplier=Decimal("1.0")
            )
            assert sell_res.signal_bias == SignalBias.BEARISH
            assert quantize_decimal(sell_res.final_composite, 4) == quantize_decimal(
                rule.bearish_threshold, 4
            )

            # Masukkan balik buy_trigger_actual ke evaluate_release -> wajib tembus tepat cutoff BUY
            buy_readings = {
                k: IndicatorReading(
                    k,
                    actual=tmap.buy_trigger_actual if k == anchor_key else fcst,
                    forecast=fcst,
                )
                for k, fcst in forecasts.items()
            }
            buy_res = evaluate_release(
                bundle_key, buy_readings, market_regime=regime, macro_multiplier=Decimal("1.0")
            )
            assert buy_res.signal_bias == SignalBias.BULLISH
            assert quantize_decimal(buy_res.final_composite, 4) == quantize_decimal(
                -rule.bullish_threshold, 4
            )

    # Uji nilai deterministik eksak: Initial Jobless Claims (Fcst 215K, sigma 12K, NORMAL +/-0.50)
    claims_norm = calculate_trigger_thresholds(
        "INITIAL_JOBLESS_CLAIMS_RELEASE",
        {"INITIAL_JOBLESS_CLAIMS": Decimal("215")},
        regime=MarketRegime.NORMAL,
    )
    assert claims_norm.buy_trigger_actual == Decimal("221")
    assert claims_norm.sell_trigger_actual == Decimal("209")
    assert claims_norm.is_multi_component is False
    assert claims_norm.footnote is None

    # Uji guardrail regime defensif pada calculate_trigger_thresholds
    geo_guarded = calculate_trigger_thresholds(
        "INITIAL_JOBLESS_CLAIMS_RELEASE",
        {"INITIAL_JOBLESS_CLAIMS": Decimal("215")},
        regime=MarketRegime.GEOPOLITICAL_RISK,
        multiplier=Decimal("1.5"),
        force_multiplier=False,
    )
    assert geo_guarded.effective_multiplier == Decimal("1.00")
    assert len(geo_guarded.warnings) == 1


def test_confluence_detection_high_confluence_and_maximum_surprise() -> None:
    """Verifikasi HIGH CONFLUENCE, MAXIMUM SURPRISE, dan TANPA BIAS PRA-RILIS."""
    high_bear = evaluate_confluence(SignalBias.BEARISH, PreReleaseBias.HAWKISH)
    assert high_bear.tag == ConfluenceTag.HIGH_CONFLUENCE

    high_bull = evaluate_confluence(SignalBias.BULLISH, PreReleaseBias.DOVISH)
    assert high_bull.tag == ConfluenceTag.HIGH_CONFLUENCE

    surprise = evaluate_confluence(SignalBias.BULLISH, PreReleaseBias.HAWKISH)
    assert surprise.tag == ConfluenceTag.MAXIMUM_SURPRISE

    no_bias = evaluate_confluence(SignalBias.BEARISH, PreReleaseBias.UNSET)
    assert no_bias.tag == ConfluenceTag.NO_PRE_RELEASE_BIAS


def test_api_pillars_thresholds_and_bank_holiday_all_day_label() -> None:
    """Verifikasi GET /api/pillars, POST /api/thresholds, confluence /api/score & All Day Holiday."""
    client = TestClient(fastapi_app)

    # 1. GET /api/pillars mencakup seluruh 4 pilar & seluruh 9 paket resmi
    pillars_resp = client.get("/api/pillars")
    assert pillars_resp.status_code == 200
    pillars_data = pillars_resp.json()
    pillars = pillars_data["pillars"]
    assert [p["key"] for p in pillars] == ["LABOR", "CPI_PPI", "PCE", "GROWTH"]

    covered = set()
    for p in pillars:
        assert p["accent_color"].startswith("#")
        assert len(p["leading_indicators"]) >= 3
        covered.update(p["bundle_keys"])
    assert covered == set(RELEASE_BUNDLES.keys())

    # Pastikan link eksternal Fed Nowcast & GDPNow terpasang
    by_pillar = {p["key"]: p for p in pillars}
    assert any(
        "clevelandfed.org" in (li["external_url"] or "")
        for li in by_pillar["CPI_PPI"]["leading_indicators"]
    )
    assert any(
        "atlantafed.org" in (li["external_url"] or "")
        for li in by_pillar["GROWTH"]["leading_indicators"]
    )

    # 2. POST /api/thresholds (format koma Indonesia & polaritas negatif)
    cpi_th = client.post(
        "/api/thresholds",
        json={
            "bundle_key": "CPI_BUNDLE",
            "forecasts": {
                "CORE_CPI_MOM": "0,3%",
                "HEADLINE_CPI_MOM": "0,2%",
                "CORE_CPI_YOY": "3,1%",
                "HEADLINE_CPI_YOY": "2,8%",
            },
            "market_regime": "NORMAL",
            "macro_multiplier": "1,0",
        },
    )
    assert cpi_th.status_code == 200
    cpi_json = cpi_th.json()
    assert cpi_json["anchor_indicator_key"] == "CORE_CPI_MOM"
    assert cpi_json["sell_operator"] == ">="
    assert cpi_json["buy_operator"] == "<="
    assert cpi_json["footnote"] is not None

    claims_th = client.post(
        "/api/thresholds",
        json={
            "bundle_key": "INITIAL_JOBLESS_CLAIMS_RELEASE",
            "forecasts": {"INITIAL_JOBLESS_CLAIMS": "215K"},
            "market_regime": "NORMAL",
            "macro_multiplier": "1.0",
        },
    )
    assert claims_th.status_code == 200
    claims_json = claims_th.json()
    assert Decimal(claims_json["buy_trigger_actual"]) == Decimal("221")
    assert Decimal(claims_json["sell_trigger_actual"]) == Decimal("209")
    assert claims_json["buy_label"] == "Aktual >= 221K"
    assert claims_json["sell_label"] == "Aktual <= 209K"

    # Validasi error saat anchor forecast kosong / regime invalid
    bad_th = client.post(
        "/api/thresholds",
        json={"bundle_key": "NFP_BUNDLE", "forecasts": {"UNEMPLOYMENT_RATE": "4.1%"}},
    )
    assert bad_th.status_code == 400

    # 3. POST /api/score menyertakan confluence & mengisi Execution_Notes otomatis
    conf_resp = client.post(
        "/api/score",
        json={
            "bundle_key": "PPI_BUNDLE",
            "readings": {"CORE_PPI_MOM": {"actual": "0.4%", "forecast": "0.2%"}},
            "market_regime": "NORMAL",
            "pre_release_bias": "HAWKISH",
        },
    )
    assert conf_resp.status_code == 200
    primary = conf_resp.json()["primary_result"]
    assert primary["confluence"]["tag"] == "HIGH CONFLUENCE"
    assert "HIGH CONFLUENCE" in primary["journal_row"]["Execution_Notes"]

    # 4. BANK_HOLIDAY tampil sebagai "Sepanjang Hari (All Day)" di provider & /api/schedule/usd
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        bq = BiquoteProvider(tmp / "bq.json")
        ff = ForexFactoryProvider(tmp / "ff.json")

        bq_events, _ = bq._parse_rows(
            [
                {
                    "id": "hol-nyd",
                    "time": "2027-01-01T00:00:00Z",
                    "countryCode": "US",
                    "currency": "USD",
                    "name": "New Year's Day",
                    "importance": "holiday",
                    "type": "holiday",
                }
            ]
        )
        assert len(bq_events) == 1
        assert bq_events[0].category == EventCategory.BANK_HOLIDAY
        assert bq_events[0].timestamp_wib == "Sepanjang Hari (All Day)"
        assert bq_events[0].timestamp_et == "Sepanjang Hari (All Day)"

        ff_events, _ = ff._parse_ff_events(
            [
                {
                    "title": "Bank Holiday",
                    "country": "USD",
                    "date": "2027-01-01T00:00:00-05:00",
                    "impact": "Holiday",
                }
            ]
        )
        assert len(ff_events) == 1
        assert ff_events[0].timestamp_wib == "Sepanjang Hari (All Day)"
        assert ff_events[0].timestamp_et == "Sepanjang Hari (All Day)"

        from data_fetcher import group_events_by_timestamp
        from models import ScheduleFetchResult

        mock_sched = ScheduleFetchResult(
            provider="biquote+forexfactory",
            events=bq_events,
            groups=group_events_by_timestamp(bq_events),
            from_cache=True,
            is_stale_cache=False,
            fetched_at_utc=datetime(2026, 12, 30, 12, 0, tzinfo=TZ_UTC),
            bank_holidays=bq_events,
        )
        with patch("api.index.fetch_enriched_schedule", return_value=mock_sched):
            sched_resp = client.get("/api/schedule/usd")
            assert sched_resp.status_code == 200
            evts = sched_resp.json()["events"]
            assert len(evts) == 1
            assert evts[0]["is_all_day"] is True
            assert evts[0]["timestamp_wib"] == "Sepanjang Hari (All Day)"
            assert evts[0]["timestamp_et"] == "Sepanjang Hari (All Day)"


# ==============================================================================
# 15. Pengujian Otomasi Telegram Cron (/api/cron/*), Dedup & Panduan 15 Menit
# ==============================================================================
def test_cron_endpoints_auth_503_401_and_bearer() -> None:
    """Verifikasi /api/cron/* mengembalikan 503 bila belum diset, 401 bila salah, & terima Bearer."""
    client = TestClient(fastapi_app)

    # 1. CRON_SECRET belum dikonfigurasi -> HTTP 503
    with patch.dict(os.environ, {"CRON_SECRET": ""}):
        r_mb = client.post("/api/cron/morning-briefing", json={"dry_run": True})
        r_nw = client.post("/api/cron/news-watcher", json={"dry_run": True})
        assert r_mb.status_code == 503
        assert r_nw.status_code == 503

    # 2. CRON_SECRET diset -> tanpa header / salah header -> HTTP 401
    with patch.dict(os.environ, {"CRON_SECRET": "TEST_CRON_SECRET_999"}):
        assert client.post("/api/cron/morning-briefing", json={"dry_run": True}).status_code == 401
        assert (
            client.post(
                "/api/cron/morning-briefing",
                json={"dry_run": True},
                headers={"X-Cron-Secret": "SALAH"},
            ).status_code
            == 401
        )
        assert client.post("/api/cron/news-watcher", json={"dry_run": True}).status_code == 401
        assert (
            client.post(
                "/api/cron/news-watcher",
                json={"dry_run": True},
                headers={"Authorization": "Bearer SALAH"},
            ).status_code
            == 401
        )

        # 3. Header X-Cron-Secret & Bearer yang benar diterima (HTTP 200)
        from models import NonUsdRadarResult, ScheduleFetchResult

        empty_sched = ScheduleFetchResult(
            provider="biquote",
            events=(),
            groups=(),
            from_cache=True,
            is_stale_cache=False,
            fetched_at_utc=datetime(2026, 12, 30, 0, 0, tzinfo=TZ_UTC),
        )
        empty_radar = NonUsdRadarResult(
            provider="forexfactory",
            events=(),
            from_cache=True,
            is_stale_cache=False,
            fetched_at_utc=datetime(2026, 12, 30, 0, 0, tzinfo=TZ_UTC),
        )
        with patch("api.index.fetch_enriched_schedule", return_value=empty_sched), patch(
            "api.index.fetch_non_usd_radar", return_value=empty_radar
        ):
            ok_x = client.post(
                "/api/cron/morning-briefing",
                json={"dry_run": True, "send_if_empty": False},
                headers={"X-Cron-Secret": "TEST_CRON_SECRET_999"},
            )
            assert ok_x.status_code == 200
            assert ok_x.json()["skipped"] is True

            ok_bearer = client.post(
                "/api/cron/news-watcher",
                json={"dry_run": True, "already_sent_keys": []},
                headers={"Authorization": "Bearer TEST_CRON_SECRET_999"},
            )
            assert ok_bearer.status_code == 200
            assert ok_bearer.json()["ok"] is True


def test_cron_morning_briefing_content_escape_and_holiday_banner() -> None:
    """Morning Briefing memuat agenda USD + ambang pra-rilis + Radar Non-USD + Holiday + escape HTML."""
    from data_fetcher import group_events_by_timestamp
    from models import CalendarEvent, NonUsdRadarEvent, NonUsdRadarResult, ScheduleFetchResult

    client = TestClient(fastapi_app)
    ref_utc = datetime(2026, 12, 30, 0, 0, 0, tzinfo=TZ_UTC)  # 07:00 WIB

    claims_evt = CalendarEvent(
        event_id="evt-claims-today",
        title="Initial Jobless Claims",
        country="USD",
        impact="High",
        timestamp_utc=datetime(2026, 12, 30, 13, 30, 0, tzinfo=TZ_UTC),
        timestamp_et=format_et(datetime(2026, 12, 30, 13, 30, 0, tzinfo=TZ_UTC)),
        timestamp_wib=format_wib(datetime(2026, 12, 30, 13, 30, 0, tzinfo=TZ_UTC)),
        forecast_raw="215K",
        previous_raw="210K",
        actual_raw="",
        forecast=Decimal("215"),
        previous=Decimal("210"),
        actual=None,
        indicator_key="INITIAL_JOBLESS_CLAIMS",
        bundle_key="INITIAL_JOBLESS_CLAIMS_RELEASE",
        provider="biquote",
        category=EventCategory.NUMERIC_BUNDLE,
        xau_impact_label="TINGGI",
    )
    fomc_evt = CalendarEvent(
        event_id="evt-fomc-today",
        title="FOMC Meeting Minutes <live>",
        country="USD",
        impact="High",
        timestamp_utc=datetime(2026, 12, 30, 15, 0, 0, tzinfo=TZ_UTC),
        timestamp_et=format_et(datetime(2026, 12, 30, 15, 0, 0, tzinfo=TZ_UTC)),
        timestamp_wib=format_wib(datetime(2026, 12, 30, 15, 0, 0, tzinfo=TZ_UTC)),
        forecast_raw="",
        previous_raw="",
        actual_raw="",
        forecast=None,
        previous=None,
        actual=None,
        indicator_key=None,
        bundle_key="FOMC_FED",
        provider="forexfactory",
        category=EventCategory.QUALITATIVE_HIGH,
        xau_impact_label="TINGGI (KUALITATIF)",
    )
    sched = ScheduleFetchResult(
        provider="biquote+forexfactory",
        events=(claims_evt, fomc_evt),
        groups=group_events_by_timestamp((claims_evt, fomc_evt)),
        from_cache=False,
        is_stale_cache=False,
        fetched_at_utc=ref_utc,
        suggest_thin_liquidity=True,
        thin_liquidity_alert="Libur Bank USD besok — waspadai spread lebar.",
    )
    radar_evt = NonUsdRadarEvent(
        event_id="rad-ecb",
        currency="EUR",
        title="ECB Rate Decision",
        impact="High",
        impact_label_id="TINGGI",
        timestamp_utc=datetime(2026, 12, 30, 12, 15, 0, tzinfo=TZ_UTC),
        timestamp_et=format_et(datetime(2026, 12, 30, 12, 15, 0, tzinfo=TZ_UTC)),
        timestamp_wib=format_wib(datetime(2026, 12, 30, 12, 15, 0, tzinfo=TZ_UTC)),
        forecast_raw="2.75%",
        previous_raw="3.00%",
        actual_raw="",
        affected_pairs=("EURUSD", "EURJPY"),
        xauusd_indirect_effect="Tidak Langsung (Sedang) — Bobot DXY ~57,6%",
        provider="forexfactory",
    )
    radar = NonUsdRadarResult(
        provider="forexfactory",
        events=(radar_evt,),
        from_cache=True,
        is_stale_cache=False,
        fetched_at_utc=ref_utc,
    )

    with patch.dict(
        os.environ,
        {
            "CRON_SECRET": "TEST_CRON_SECRET_MB",
            "WEB_APP_URL": "https://news-analys.vercel.app",
        },
    ), patch("api.index.now_utc", return_value=ref_utc), patch(
        "api.index.fetch_enriched_schedule", return_value=sched
    ), patch(
        "api.index.fetch_non_usd_radar", return_value=radar
    ):
        resp = client.post(
            "/api/cron/morning-briefing",
            json={"dry_run": True},
            headers={"X-Cron-Secret": "TEST_CRON_SECRET_MB"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["usd_event_count"] == 2
        assert data["radar_event_count"] == 1
        assert data["thin_liquidity_detected"] is True
        assert data["recommended_regime"] == "THIN_LIQUIDITY"
        preview = data["preview"]
        assert "PERINGATAN LIKUIDITAS TIPIS" in preview
        assert "Initial Jobless Claims" in preview
        assert "FOMC Meeting Minutes &lt;live&gt;" in preview
        assert "<live>" not in preview
        assert "BUY &gt;=" in preview and "SELL &lt;=" in preview
        assert "ECB Rate Decision" in preview
        assert "https://news-analys.vercel.app" in preview


def test_cron_news_watcher_pre_release_windows_and_dedup() -> None:
    """Jendela T-20m memicu (numerik & kualitatif), T-60m diabaikan, & already_sent_keys dedup."""
    from data_fetcher import group_events_by_timestamp
    from models import CalendarEvent, ScheduleFetchResult

    client = TestClient(fastapi_app)
    ref_utc = datetime(2026, 12, 30, 13, 10, 0, tzinfo=TZ_UTC)

    claims_20m = CalendarEvent(
        event_id="claims-20m",
        title="Initial Jobless Claims",
        country="USD",
        impact="High",
        timestamp_utc=ref_utc + timedelta(minutes=20),
        timestamp_et=format_et(ref_utc + timedelta(minutes=20)),
        timestamp_wib=format_wib(ref_utc + timedelta(minutes=20)),
        forecast_raw="215K",
        previous_raw="210K",
        actual_raw="",
        forecast=Decimal("215"),
        previous=Decimal("210"),
        actual=None,
        indicator_key="INITIAL_JOBLESS_CLAIMS",
        bundle_key="INITIAL_JOBLESS_CLAIMS_RELEASE",
        provider="biquote",
        category=EventCategory.NUMERIC_BUNDLE,
        xau_impact_label="TINGGI",
    )
    fomc_20m = CalendarEvent(
        event_id="fomc-20m",
        title="FOMC Meeting Minutes",
        country="USD",
        impact="High",
        timestamp_utc=ref_utc + timedelta(minutes=20),
        timestamp_et=format_et(ref_utc + timedelta(minutes=20)),
        timestamp_wib=format_wib(ref_utc + timedelta(minutes=20)),
        forecast_raw="",
        previous_raw="",
        actual_raw="",
        forecast=None,
        previous=None,
        actual=None,
        indicator_key=None,
        bundle_key="FOMC_FED",
        provider="forexfactory",
        category=EventCategory.QUALITATIVE_HIGH,
        xau_impact_label="TINGGI (KUALITATIF)",
    )
    gdp_60m = CalendarEvent(
        event_id="gdp-60m",
        title="Advance GDP q/q",
        country="USD",
        impact="High",
        timestamp_utc=ref_utc + timedelta(minutes=60),
        timestamp_et=format_et(ref_utc + timedelta(minutes=60)),
        timestamp_wib=format_wib(ref_utc + timedelta(minutes=60)),
        forecast_raw="2.8%",
        previous_raw="2.5%",
        actual_raw="",
        forecast=Decimal("2.8"),
        previous=Decimal("2.5"),
        actual=None,
        indicator_key="GDP_QOQ",
        bundle_key="GDP_QOQ_RELEASE",
        provider="biquote",
        category=EventCategory.NUMERIC_BUNDLE,
        xau_impact_label="TINGGI",
    )

    events = (claims_20m, fomc_20m, gdp_60m)
    sched = ScheduleFetchResult(
        provider="biquote+forexfactory",
        events=events,
        groups=group_events_by_timestamp(events),
        from_cache=False,
        is_stale_cache=False,
        fetched_at_utc=ref_utc,
    )

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        test_settings = load_settings(base_dir=tmp_path)
        from dataclasses import replace as dc_replace

        patched_settings = dc_replace(
            test_settings,
            cron_secret="TEST_CRON_PRE_DEDUP",
            telegram_bot_token="111222333:TEST_FAKE_BOT_TOKEN_AAA",
            telegram_chat_id="999888777",
            telegram_enabled=True,
            web_app_url="https://news-analys.vercel.app",
        )
        mock_http_ok = MagicMock()
        mock_http_ok.status_code = 200
        mock_http_ok.json.return_value = {"ok": True}

        with patch("api.index._get_settings", return_value=patched_settings), patch(
            "api.index.now_utc", return_value=ref_utc
        ), patch("api.index.fetch_enriched_schedule", return_value=sched), patch(
            "requests.Session.post", return_value=mock_http_ok
        ) as mock_post:
            # 1. Panggilan pertama: memicu Claims (T-20m) & FOMC (T-20m), mengabaikan GDP (T-60m)
            first_resp = client.post(
                "/api/cron/news-watcher",
                json={"already_sent_keys": [], "dry_run": False},
                headers={"X-Cron-Secret": "TEST_CRON_PRE_DEDUP"},
            )
            assert first_resp.status_code == 200
            first_data = first_resp.json()
            assert first_data["newly_sent_keys"] == ["pre:claims-20m", "pre:fomc-20m"]
            assert mock_post.call_count == 2

            claims_alert = next(a for a in first_data["alerts_sent"] if a["key"] == "pre:claims-20m")
            assert "Aktual &gt;= 221K" in claims_alert["preview"]
            assert "Aktual &lt;= 209K" in claims_alert["preview"]
            assert "SERENTAK" in claims_alert["preview"]

            fomc_alert = next(a for a in first_data["alerts_sent"] if a["key"] == "pre:fomc-20m")
            assert "Hawkish USD" in fomc_alert["preview"]
            assert "15 menit" in fomc_alert["preview"]

            # 2. Panggilan kedua dengan already_sent_keys -> 0 pengiriman duplikat
            dup_resp = client.post(
                "/api/cron/news-watcher",
                json={"already_sent_keys": ["pre:claims-20m", "pre:fomc-20m"], "dry_run": False},
                headers={"X-Cron-Secret": "TEST_CRON_PRE_DEDUP"},
            )
            assert dup_resp.status_code == 200
            assert dup_resp.json()["newly_sent_keys"] == []
            assert mock_post.call_count == 2


def test_cron_news_watcher_post_release_autoscore_and_serentak() -> None:
    """Auto-scoring T+0 menghitung exact Decimal & menggabungkan rilis [SERENTAK] + dedup."""
    from dataclasses import replace as dc_replace
    from data_fetcher import group_events_by_timestamp
    from models import CalendarEvent, ScheduleFetchResult

    client = TestClient(fastapi_app)
    release_ts = datetime(2026, 12, 30, 13, 30, 0, tzinfo=TZ_UTC)
    check_ts = release_ts + timedelta(minutes=3)  # T+3m (di dalam jendela -15..0)

    # GDP panas (+1.00) + Claims naik tajam (-1.50) -> KONFLIK LINTAS-PAKET (TUNGGU 15 MENIT)
    gdp_evt = CalendarEvent(
        event_id="gdp-live",
        title="Advance GDP q/q",
        country="USD",
        impact="High",
        timestamp_utc=release_ts,
        timestamp_et=format_et(release_ts),
        timestamp_wib=format_wib(release_ts),
        forecast_raw="3.0%",
        previous_raw="2.8%",
        actual_raw="3.3%",
        forecast=Decimal("3.0"),
        previous=Decimal("2.8"),
        actual=Decimal("3.3"),
        indicator_key="GDP_QOQ",
        bundle_key="GDP_QOQ_RELEASE",
        provider="biquote",
        category=EventCategory.NUMERIC_BUNDLE,
        xau_impact_label="TINGGI",
    )
    claims_evt = CalendarEvent(
        event_id="claims-live",
        title="Initial Jobless Claims",
        country="USD",
        impact="High",
        timestamp_utc=release_ts,
        timestamp_et=format_et(release_ts),
        timestamp_wib=format_wib(release_ts),
        forecast_raw="215K",
        previous_raw="210K",
        actual_raw="233K",
        forecast=Decimal("215"),
        previous=Decimal("210"),
        actual=Decimal("233"),
        indicator_key="INITIAL_JOBLESS_CLAIMS",
        bundle_key="INITIAL_JOBLESS_CLAIMS_RELEASE",
        provider="biquote",
        category=EventCategory.NUMERIC_BUNDLE,
        xau_impact_label="TINGGI",
    )

    events = (gdp_evt, claims_evt)
    sched = ScheduleFetchResult(
        provider="biquote",
        events=events,
        groups=group_events_by_timestamp(events),
        from_cache=False,
        is_stale_cache=False,
        fetched_at_utc=check_ts,
    )

    with tempfile.TemporaryDirectory() as tmp_dir:
        base_settings = load_settings(base_dir=Path(tmp_dir))
        patched_settings = dc_replace(
            base_settings,
            cron_secret="TEST_CRON_POST",
            telegram_bot_token="111222333:TEST_FAKE_BOT_TOKEN_BBB",
            telegram_chat_id="999888777",
            telegram_enabled=True,
        )
        mock_http_ok = MagicMock()
        mock_http_ok.status_code = 200
        mock_http_ok.json.return_value = {"ok": True}

        with patch("api.index._get_settings", return_value=patched_settings), patch(
            "api.index.now_utc", return_value=check_ts
        ), patch("api.index.fetch_enriched_schedule", return_value=sched), patch(
            "requests.Session.post", return_value=mock_http_ok
        ):
            resp = client.post(
                "/api/cron/news-watcher",
                json={"already_sent_keys": [], "dry_run": False},
                headers={"X-Cron-Secret": "TEST_CRON_POST"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["newly_sent_keys"] == [
                "post:GDP_QOQ_RELEASE:2026-12-30T13:30:00Z",
                "post:INITIAL_JOBLESS_CLAIMS_RELEASE:2026-12-30T13:30:00Z",
            ]
            assert len(data["alerts_sent"]) == 1
            alert = data["alerts_sent"][0]
            assert alert["type"] == "post_release_simultaneous"
            assert alert["has_cross_conflict"] is True
            assert "KONFLIK LINTAS-PAKET (TUNGGU 15 MENIT)" in alert["preview"]
            assert "pullback FVG" in alert["preview"]
            assert "+1.00" in alert["preview"] and "-1.50" in alert["preview"]


def test_conflict_post_15m_guidance_and_cron_secret_redaction() -> None:
    """Panduan pasca-15m muncul pada KONFLIK & CRON_SECRET disensor menjadi [REDACTED]."""
    _, _, ppi_conflict = _evaluate_ppi_scenarios()
    tg_html = build_telegram_html(ppi_conflict)
    assert "KONFLIK / CAMPURAN (TUNGGU 15 MENIT)" in tg_html
    assert "Panduan Pasca-15 Menit" in tg_html
    assert "pullback FVG" in tg_html
    assert "50%" in tg_html

    # Pastikan public/app.js memuat teks panduan yang sama untuk panel kuning Web UI
    app_js = Path(__file__).resolve().parent.joinpath("public", "app.js").read_text(encoding="utf-8")
    assert "Setelah 15 menit, jika 4/4 checklist (DXY, US10Y, Spread, Candle M5)" in app_js
    assert "Kirim Otomatis ke Telegram saat Hitung" in (
        Path(__file__).resolve().parent.joinpath("public", "index.html").read_text(encoding="utf-8")
    )

    # Pastikan CRON_SECRET & TELEGRAM_BOT_TOKEN selalu disensor oleh sanitize_secrets()
    fake_cron = "SUPER_SECRET_CRON_TOKEN_ABC123"
    with patch.dict(os.environ, {"CRON_SECRET": fake_cron}):
        cleaned = sanitize_secrets(f"Gagal validasi {fake_cron} bot123456:AAFakeBotToken_XYZ")
        assert fake_cron not in cleaned
        assert "AAFakeBotToken_XYZ" not in cleaned
        assert "[REDACTED]" in cleaned

    # Pastikan vercel.json tidak memuat blok crons (sesuai batas Vercel Hobby)
    vj = json.loads(Path(__file__).resolve().parent.joinpath("vercel.json").read_text(encoding="utf-8"))
    assert "crons" not in vj


# ==============================================================================
# 16. Pengujian Mode Auto-Pantau Live, Rate-Limit 10s & Auto-Isi Tahap 1 (v2.3.0)
# ==============================================================================
def test_live_watch_waiting_and_armed_states_return_thresholds() -> None:
    """GET /api/live-watch pada WAITING/ARMED mengembalikan prefill & ambang exact Decimal."""
    from data_fetcher import group_events_by_timestamp
    from models import CalendarEvent, ScheduleFetchResult

    client = TestClient(fastapi_app)
    now_armed = datetime(2026, 12, 30, 13, 10, 0, tzinfo=TZ_UTC)
    release_ts = now_armed + timedelta(minutes=20)  # ARMED (<= 30m)

    claims_evt = CalendarEvent(
        event_id="lw-claims-armed",
        title="Initial Jobless Claims",
        country="USD",
        impact="High",
        timestamp_utc=release_ts,
        timestamp_et=format_et(release_ts),
        timestamp_wib=format_wib(release_ts),
        forecast_raw="215K",
        previous_raw="210K",
        actual_raw="",
        forecast=Decimal("215"),
        previous=Decimal("210"),
        actual=None,
        indicator_key="INITIAL_JOBLESS_CLAIMS",
        bundle_key="INITIAL_JOBLESS_CLAIMS_RELEASE",
        provider="biquote",
        category=EventCategory.NUMERIC_BUNDLE,
        xau_impact_label="TINGGI",
    )
    sched = ScheduleFetchResult(
        provider="biquote",
        events=(claims_evt,),
        groups=group_events_by_timestamp((claims_evt,)),
        from_cache=True,
        is_stale_cache=False,
        fetched_at_utc=now_armed,
    )

    with patch("api.index.now_utc", return_value=now_armed), patch(
        "api.index.fetch_live_enriched_schedule", return_value=sched
    ):
        resp_armed = client.get("/api/live-watch")
        assert resp_armed.status_code == 200
        d = resp_armed.json()
        assert d["ok"] is True
        assert d["watch_state"] == "ARMED"
        assert d["auto_signal"] is None
        assert d["target_event"]["primary_bundle_key"] == "INITIAL_JOBLESS_CLAIMS_RELEASE"
        assert d["prefilled_components"]["INITIAL_JOBLESS_CLAIMS_RELEASE"]["INITIAL_JOBLESS_CLAIMS"]["forecast"] == "215"
        tmap = d["thresholds"]["INITIAL_JOBLESS_CLAIMS_RELEASE"]
        assert Decimal(tmap["buy_trigger_actual"]) == Decimal("221")
        assert Decimal(tmap["sell_trigger_actual"]) == Decimal("209")

    # Uji state WAITING (> 30m)
    now_waiting = release_ts - timedelta(minutes=90)
    with patch("api.index.now_utc", return_value=now_waiting), patch(
        "api.index.fetch_live_enriched_schedule", return_value=sched
    ):
        resp_wait = client.get("/api/live-watch")
        assert resp_wait.status_code == 200
        assert resp_wait.json()["watch_state"] == "WAITING"
        assert resp_wait.json()["auto_signal"] is None

    # Uji state POLLING_ACTUAL (-20m..0m tanpa actual)
    now_poll = release_ts + timedelta(minutes=2)
    with patch("api.index.now_utc", return_value=now_poll), patch(
        "api.index.fetch_live_enriched_schedule", return_value=sched
    ):
        resp_poll = client.get("/api/live-watch")
        assert resp_poll.status_code == 200
        assert resp_poll.json()["watch_state"] == "POLLING_ACTUAL"
        assert resp_poll.json()["auto_signal"] is None


def test_live_watch_actual_ready_single_and_simultaneous_autoscore() -> None:
    """GET /api/live-watch pada ACTUAL_READY otomatis menghitung sinyal tunggal & [SERENTAK]."""
    from data_fetcher import group_events_by_timestamp
    from models import CalendarEvent, ScheduleFetchResult

    client = TestClient(fastapi_app)
    release_ts = datetime(2026, 12, 30, 13, 30, 0, tzinfo=TZ_UTC)
    now_after = release_ts + timedelta(minutes=2)

    # 1. Single bundle polaritas negatif: Claims 233K vs 215K -> -(18)/12 = -1.50 (BULLISH VALID KUAT)
    claims_live = CalendarEvent(
        event_id="lw-claims-live",
        title="Initial Jobless Claims",
        country="USD",
        impact="High",
        timestamp_utc=release_ts,
        timestamp_et=format_et(release_ts),
        timestamp_wib=format_wib(release_ts),
        forecast_raw="215K",
        previous_raw="210K",
        actual_raw="233K",
        forecast=Decimal("215"),
        previous=Decimal("210"),
        actual=Decimal("233"),
        indicator_key="INITIAL_JOBLESS_CLAIMS",
        bundle_key="INITIAL_JOBLESS_CLAIMS_RELEASE",
        provider="biquote",
        category=EventCategory.NUMERIC_BUNDLE,
        xau_impact_label="TINGGI",
    )
    sched_single = ScheduleFetchResult(
        provider="biquote",
        events=(claims_live,),
        groups=group_events_by_timestamp((claims_live,)),
        from_cache=False,
        is_stale_cache=False,
        fetched_at_utc=now_after,
    )
    with patch("api.index.now_utc", return_value=now_after), patch(
        "api.index.fetch_live_enriched_schedule", return_value=sched_single
    ):
        r_single = client.get("/api/live-watch", params={"pre_release_bias": "DOVISH"})
        assert r_single.status_code == 200
        ds = r_single.json()
        assert ds["watch_state"] == "ACTUAL_READY"
        assert ds["auto_signal"] is not None
        assert ds["auto_signal"]["is_simultaneous"] is False
        prim = ds["auto_signal"]["primary_result"]
        assert prim["final_composite"] == "-1.5000"
        assert prim["signal_key"] == "BULLISH"
        assert prim["magnitude_label"] == "KUAT"
        assert prim["confluence"]["tag"] == "HIGH CONFLUENCE"

    # 2. Simultaneous [SERENTAK]: GDP panas (+1.00) vs Claims lemah (-1.50) -> CROSS_CONFLICT
    gdp_live = CalendarEvent(
        event_id="lw-gdp-live",
        title="Advance GDP q/q",
        country="USD",
        impact="High",
        timestamp_utc=release_ts,
        timestamp_et=format_et(release_ts),
        timestamp_wib=format_wib(release_ts),
        forecast_raw="3.0%",
        previous_raw="2.8%",
        actual_raw="3.3%",
        forecast=Decimal("3.0"),
        previous=Decimal("2.8"),
        actual=Decimal("3.3"),
        indicator_key="GDP_QOQ",
        bundle_key="GDP_QOQ_RELEASE",
        provider="biquote",
        category=EventCategory.NUMERIC_BUNDLE,
        xau_impact_label="TINGGI",
    )
    sched_sim = ScheduleFetchResult(
        provider="biquote",
        events=(gdp_live, claims_live),
        groups=group_events_by_timestamp((gdp_live, claims_live)),
        from_cache=False,
        is_stale_cache=False,
        fetched_at_utc=now_after,
    )
    with patch("api.index.now_utc", return_value=now_after), patch(
        "api.index.fetch_live_enriched_schedule", return_value=sched_sim
    ):
        r_sim = client.get("/api/live-watch")
        assert r_sim.status_code == 200
        dsim = r_sim.json()
        assert dsim["watch_state"] == "ACTUAL_READY"
        assert dsim["target_event"]["is_concurrent"] is True
        assert dsim["auto_signal"]["is_simultaneous"] is True
        assert dsim["auto_signal"]["cross_bundle"]["has_cross_conflict"] is True
        assert dsim["auto_signal"]["cross_bundle"]["status"] == "KONFLIK LINTAS-PAKET (TUNGGU 15 MENIT)"


def test_live_watch_qualitative_fomc_returns_qualitative_only() -> None:
    """Target kualitatif FOMC mengembalikan QUALITATIVE_ONLY tanpa crash Z-Score."""
    from data_fetcher import group_events_by_timestamp
    from models import CalendarEvent, ScheduleFetchResult

    client = TestClient(fastapi_app)
    now_utc_dt = datetime(2026, 12, 30, 18, 45, 0, tzinfo=TZ_UTC)
    fomc_ts = now_utc_dt + timedelta(minutes=15)

    fomc_evt = CalendarEvent(
        event_id="lw-fomc",
        title="FOMC Meeting Minutes",
        country="USD",
        impact="High",
        timestamp_utc=fomc_ts,
        timestamp_et=format_et(fomc_ts),
        timestamp_wib=format_wib(fomc_ts),
        forecast_raw="",
        previous_raw="",
        actual_raw="",
        forecast=None,
        previous=None,
        actual=None,
        indicator_key=None,
        bundle_key="FOMC_FED",
        provider="forexfactory",
        category=EventCategory.QUALITATIVE_HIGH,
        xau_impact_label="TINGGI (KUALITATIF)",
    )
    sched = ScheduleFetchResult(
        provider="forexfactory",
        events=(fomc_evt,),
        groups=group_events_by_timestamp((fomc_evt,)),
        from_cache=True,
        is_stale_cache=False,
        fetched_at_utc=now_utc_dt,
    )

    with patch("api.index.now_utc", return_value=now_utc_dt), patch(
        "api.index.fetch_live_enriched_schedule", return_value=sched
    ):
        resp = client.get("/api/live-watch")
        assert resp.status_code == 200
        d = resp.json()
        assert d["watch_state"] == "QUALITATIVE_ONLY"
        assert d["auto_signal"] is None
        assert d["thresholds"] == {}
        assert d["qualitative_guidance"] is not None
        assert "15 menit" in d["qualitative_guidance"]["protocol"]


def test_fetch_live_enriched_schedule_rate_limit_guard_10s() -> None:
    """Guard 10 detik mencegah hit HTTP ganda ke Biquote meski force_refresh=True."""
    from data_fetcher import fetch_live_enriched_schedule

    clear_memory_cache()
    with tempfile.TemporaryDirectory() as tmp_dir:
        base_dir = Path(tmp_dir)
        test_settings = load_settings(base_dir=base_dir)
        sample_bq = [
            {
                "id": "rl-1",
                "time": "2026-12-30T13:30:00Z",
                "countryCode": "US",
                "currency": "USD",
                "name": "Initial Jobless Claims",
                "importance": "high",
                "unit": "none",
                "multiplier": "thousands",
                "actual": None,
                "forecast": 215,
                "previous": 210,
            }
        ]
        mock_bq_resp = MagicMock()
        mock_bq_resp.status_code = 200
        mock_bq_resp.json.return_value = sample_bq

        mock_ff_resp = MagicMock()
        mock_ff_resp.status_code = 200
        mock_ff_resp.json.return_value = []

        def fake_get(url: str, *args: Any, **kwargs: Any) -> MagicMock:
            _ = (args, kwargs)
            return mock_bq_resp if "biquote" in url else mock_ff_resp

        t0 = datetime(2026, 12, 30, 13, 25, 0, tzinfo=TZ_UTC)
        with patch("requests.Session.get", side_effect=fake_get) as mock_get:
            # 1. Panggilan pertama (t0): memanggil Biquote + FF (1x masing-masing)
            fetch_live_enriched_schedule(
                test_settings, force_refresh=True, min_refresh_interval_sec=10, reference_utc=t0
            )
            calls_after_first = mock_get.call_count
            bq_calls_first = sum(1 for c in mock_get.call_args_list if "biquote" in str(c))
            assert bq_calls_first == 1

            # 2. Panggilan kedua t0+4s dengan force_refresh=True -> DITAHAN guard 10 detik (0 hit Biquote baru!)
            snap_throttled = fetch_live_enriched_schedule(
                test_settings,
                force_refresh=True,
                min_refresh_interval_sec=10,
                reference_utc=t0 + timedelta(seconds=4),
            )
            assert snap_throttled.from_cache is True
            assert mock_get.call_count == calls_after_first

            # 3. Panggilan ketiga t0+12s dengan force_refresh=True -> LOLOS guard 10 detik (hit Biquote ke-2)
            fetch_live_enriched_schedule(
                test_settings,
                force_refresh=True,
                min_refresh_interval_sec=10,
                reference_utc=t0 + timedelta(seconds=12),
            )
            bq_calls_after = sum(1 for c in mock_get.call_args_list if "biquote" in str(c))
            assert bq_calls_after == 2

    clear_memory_cache()


def test_leading_indicators_auto_exact_decimal_classification() -> None:
    """GET /api/leading-indicators/auto mengklasifikasikan ADP, Claims (-), ISM & JOLTS exact Decimal."""
    from dataclasses import replace as dc_replace
    from data_fetcher import _classify_leading_records

    client = TestClient(fastapi_app)
    ts_base = datetime(2026, 12, 30, 13, 30, 0, tzinfo=TZ_UTC)

    records = [
        {
            "title": "ADP Non-Farm Employment Change",
            "timestamp_utc": ts_base,
            "actual_raw": "210K",
            "forecast_raw": "180K",
            "actual_disp": "210K",
            "forecast_disp": "180K",
            "multiplier": "thousands",
            "unit": "none",
            "source": "biquote",
        },
        {
            "title": "Initial Jobless Claims",
            "timestamp_utc": ts_base,
            "actual_raw": "225K",
            "forecast_raw": "215K",
            "actual_disp": "225K",
            "forecast_disp": "215K",
            "multiplier": "thousands",
            "unit": "none",
            "source": "biquote",
        },
        {
            "title": "ISM Manufacturing PMI",
            "timestamp_utc": ts_base,
            "actual_raw": "49.5",
            "forecast_raw": "49.0",
            "actual_disp": "49.5",
            "forecast_disp": "49.0",
            "multiplier": "none",
            "unit": "none",
            "source": "biquote",
        },
        {
            "title": "JOLTS Job Openings",
            "timestamp_utc": ts_base,
            "actual_raw": "7.90M",
            "forecast_raw": "7.70M",
            "actual_disp": "7.90M",
            "forecast_disp": "7.70M",
            "multiplier": "none",
            "unit": "none",
            "source": "biquote",
        },
        {
            "title": "ISM Manufacturing Prices",
            "timestamp_utc": ts_base,
            "actual_raw": "56.0",
            "forecast_raw": "54.0",
            "actual_disp": "56.0",
            "forecast_disp": "54.0",
            "multiplier": "none",
            "unit": "none",
            "source": "biquote",
        },
        {
            "title": "Core CPI m/m",
            "timestamp_utc": ts_base,
            "actual_raw": "0.2%",
            "forecast_raw": "0.3%",
            "actual_disp": "0.2%",
            "forecast_disp": "0.3%",
            "multiplier": "none",
            "unit": "percent",
            "source": "biquote",
        },
        {
            "title": "Core PPI m/m",
            "timestamp_utc": ts_base,
            "actual_raw": "0.4%",
            "forecast_raw": "0.2%",
            "actual_disp": "0.4%",
            "forecast_disp": "0.2%",
            "multiplier": "none",
            "unit": "percent",
            "source": "biquote",
        },
        {
            "title": "CB Consumer Confidence",
            "timestamp_utc": ts_base,
            "actual_raw": "105.0",
            "forecast_raw": "102.0",
            "actual_disp": "105.0",
            "forecast_disp": "102.0",
            "multiplier": "none",
            "unit": "none",
            "source": "biquote",
        },
    ]

    classified = _classify_leading_records(records)
    by_id = {c["indicator_id"]: c for c in classified}

    # ADP: 210 - 180 = +30 >= +15 -> HAWKISH
    assert by_id["ADP_NFP"]["bias"] == "HAWKISH"
    # Claims (polaritas terbalik): 225 - 215 = +10 >= +5 -> DOVISH
    assert by_id["CLAIMS_4W_TREND"]["bias"] == "DOVISH"
    # ISM PMI: 49.5 < 50 -> tetap DOVISH meski di atas Forecast 49.0!
    assert by_id["ISM_EMPLOYMENT"]["bias"] == "DOVISH"
    assert by_id["ISM_PMI_TREND"]["bias"] == "DOVISH"
    # JOLTS: 7.90 - 7.70 = +0.20 >= +0.15 -> HAWKISH
    assert by_id["JOLTS_OPENINGS"]["bias"] == "HAWKISH"
    # ISM Prices: 56 > 54 -> HAWKISH
    assert by_id["ISM_PRICES_PAID"]["bias"] == "HAWKISH"
    # Core CPI: 0.2 < 0.3 -> DOVISH (untuk Pilar PCE)
    assert by_id["RECENT_CPI_RESULT"]["bias"] == "DOVISH"
    # Core PPI: 0.4 > 0.2 -> HAWKISH (untuk Pilar CPI_PPI & PCE)
    assert by_id["RECENT_PPI_RESULT"]["bias"] == "HAWKISH"
    assert by_id["RECENT_PPI_FOR_PCE"]["bias"] == "HAWKISH"
    # Consumer Confidence: 105 > 102 -> HAWKISH
    assert by_id["CONSUMER_CONFIDENCE"]["bias"] == "HAWKISH"

    # Uji endpoint GET /api/leading-indicators/auto mengembalikan struktur & manual_optional
    from models import ScheduleFetchResult

    fake_sched = ScheduleFetchResult(
        provider="biquote",
        events=(),
        groups=(),
        from_cache=True,
        is_stale_cache=False,
        fetched_at_utc=ts_base,
    )
    with patch("api.index.fetch_auto_leading_indicators", return_value=(classified, fake_sched)):
        resp = client.get("/api/leading-indicators/auto")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert len(body["indicators"]) == len(classified)
        opt_ids = {m["indicator_id"] for m in body["manual_optional"]}
        assert "CLEVELAND_CPI_NOWCAST" in opt_ids
        assert "ATLANTA_GDPNOW" in opt_ids
        assert "WTI_GASOLINE_TREND" in opt_ids
        assert "REDBOOK_RETAIL" in opt_ids
        assert all(m["source"] == "MANUAL_OPTIONAL" for m in body["manual_optional"])


# ==============================================================================
# 17. Pengujian v2.4.0: Decoupled FOMC Alert, Libur Bank 48 Jam & Placeholder
# ==============================================================================
def test_live_watch_decouples_qualitative_alert_and_numeric_target() -> None:
    """GET /api/live-watch memisahkan qualitative_alert (FOMC) & numeric_target (Claims)."""
    from data_fetcher import group_events_by_timestamp
    from models import CalendarEvent, ScheduleFetchResult

    client = TestClient(fastapi_app)
    h_resp = client.get("/api/health", params={"check_schedule": "false"})
    assert h_resp.status_code == 200
    assert h_resp.json()["version"] == "2.4.0"

    now_dt = datetime(2026, 12, 29, 17, 47, 0, tzinfo=TZ_UTC)
    fomc_ts = now_dt + timedelta(hours=1, minutes=13)  # Lebih dekat secara kronologis
    claims_ts = datetime(2026, 12, 31, 13, 30, 0, tzinfo=TZ_UTC)  # Paket numerik berikutnya

    fomc_evt = CalendarEvent(
        event_id="v24-fomc",
        title="FOMC Minutes",
        country="USD",
        impact="High",
        timestamp_utc=fomc_ts,
        timestamp_et=format_et(fomc_ts),
        timestamp_wib=format_wib(fomc_ts),
        forecast_raw="",
        previous_raw="",
        actual_raw="",
        forecast=None,
        previous=None,
        actual=None,
        indicator_key=None,
        bundle_key="FOMC_FED",
        provider="forexfactory",
        category=EventCategory.QUALITATIVE_HIGH,
        xau_impact_label="TINGGI (KUALITATIF)",
    )
    claims_evt = CalendarEvent(
        event_id="v24-claims",
        title="Initial Jobless Claims",
        country="USD",
        impact="High",
        timestamp_utc=claims_ts,
        timestamp_et=format_et(claims_ts),
        timestamp_wib=format_wib(claims_ts),
        forecast_raw="188K",
        previous_raw="181K",
        actual_raw="",
        forecast=Decimal("188"),
        previous=Decimal("181"),
        actual=None,
        indicator_key="INITIAL_JOBLESS_CLAIMS",
        bundle_key="INITIAL_JOBLESS_CLAIMS_RELEASE",
        provider="biquote",
        category=EventCategory.NUMERIC_BUNDLE,
        xau_impact_label="TINGGI",
    )
    sched = ScheduleFetchResult(
        provider="biquote+forexfactory",
        events=(fomc_evt, claims_evt),
        groups=group_events_by_timestamp((fomc_evt, claims_evt)),
        from_cache=True,
        is_stale_cache=False,
        fetched_at_utc=now_dt,
    )

    with patch("api.index.now_utc", return_value=now_dt), patch(
        "api.index.fetch_live_enriched_schedule", return_value=sched
    ):
        resp = client.get("/api/live-watch")
        assert resp.status_code == 200
        d = resp.json()
        assert d["watch_state"] == "WAITING"
        # Qualitative alert tetap muncul meski numeric target aktif
        assert d["qualitative_alert"] is not None
        assert d["qualitative_alert"]["title"] == "FOMC Minutes"
        assert "15 menit" in d["qualitative_alert"]["protocol"]
        # Numeric target tidak ter-hijack oleh FOMC Minutes & thresholds terisi
        assert d["numeric_target"] is not None
        assert d["numeric_target"]["primary_bundle_key"] == "INITIAL_JOBLESS_CLAIMS_RELEASE"
        assert d["numeric_target"]["pillar_key"] == "LABOR"
        tmap = d["numeric_target"]["thresholds"]["INITIAL_JOBLESS_CLAIMS_RELEASE"]
        assert Decimal(tmap["buy_trigger_actual"]) == Decimal("194")
        assert Decimal(tmap["sell_trigger_actual"]) == Decimal("182")
        # Field top-level kompatibel ke belakang
        assert d["target_event"]["primary_bundle_key"] == "INITIAL_JOBLESS_CLAIMS_RELEASE"
        assert "INITIAL_JOBLESS_CLAIMS_RELEASE" in d["thresholds"]


def test_thin_liquidity_48h_lookahead_new_year_holiday() -> None:
    """Lookahead 48 jam: Libur Bank USD/Global (New Year) di H+2 memicu THIN_LIQUIDITY."""
    from data_fetcher import find_thin_liquidity_holidays

    with tempfile.TemporaryDirectory() as tmp_dir:
        ff = ForexFactoryProvider(Path(tmp_dir) / "ff48.json")
        # 2026-12-30 00:47 WIB (2026-12-29 12:47 EST) -> 2027-01-01 adalah H+2 WIB
        ref_utc = datetime(2026, 12, 29, 17, 47, 0, tzinfo=TZ_UTC)

        _, ny_hols = ff._parse_ff_events(
            [
                {
                    "title": "New Year's Day",
                    "country": "USD",
                    "date": "2027-01-01T00:00:00-05:00",
                    "impact": "Holiday",
                }
            ]
        )
        suggest_ny, alert_ny, detected_ny = find_thin_liquidity_holidays(
            ny_hols, reference_utc=ref_utc
        )
        assert suggest_ny is True
        assert alert_ny is not None and "48 JAM" in alert_ny
        assert len(detected_ny) == 1
        assert detected_ny[0].timestamp_wib == "Sepanjang Hari (All Day)"

        # EUR New Year's Day (Global keyword) di H+2 juga memicu proteksi akhir tahun
        _, eur_ny = ff._parse_ff_events(
            [
                {
                    "title": "New Year's Day",
                    "country": "EUR",
                    "date": "2027-01-01T00:00:00-05:00",
                    "impact": "Holiday",
                }
            ]
        )
        suggest_eur_ny, _, _ = find_thin_liquidity_holidays(eur_ny, reference_utc=ref_utc)
        assert suggest_eur_ny is True

        # Non-global single JPY Bank Holiday di H+1 tetap False
        ref_dec31 = datetime(2026, 12, 31, 12, 0, 0, tzinfo=TZ_UTC)
        _, jpy_single = ff._parse_ff_events(
            [
                {
                    "title": "Bank Holiday",
                    "country": "JPY",
                    "date": "2027-01-01T00:00:00-05:00",
                    "impact": "Holiday",
                }
            ]
        )
        suggest_jpy, _, _ = find_thin_liquidity_holidays(jpy_single, reference_utc=ref_dec31)
        assert suggest_jpy is False


def test_bundles_include_realistic_per_indicator_placeholders() -> None:
    """GET /api/bundles & /api/pillars menyertakan placeholder realistis per indikator."""
    client = TestClient(fastapi_app)
    b_resp = client.get("/api/bundles")
    assert b_resp.status_code == 200
    b_data = b_resp.json()
    ind_map = {item["key"]: item["placeholder"] for item in b_data["indicators"]}

    assert ind_map["UNEMPLOYMENT_RATE"] == "mis. 4,1%"
    assert ind_map["INITIAL_JOBLESS_CLAIMS"] == "mis. 190K"
    assert ind_map["NFP"] == "mis. 180K"
    assert ind_map["GDP_QOQ"] == "mis. 2,5%"
    assert ind_map["ISM_MFG_PMI"] == "mis. 52,0"
    assert ind_map["ISM_SERVICES_PMI"] == "mis. 52,0"
    assert ind_map["CORE_CPI_MOM"] == "mis. 0,3%"
    assert ind_map["CORE_CPI_YOY"] == "mis. 2,8%"
    assert ind_map["CORE_PCE_YOY"] == "mis. 2,8%"

    # Pastikan placeholder juga ikut pada komponen di /api/pillars
    p_resp = client.get("/api/pillars")
    assert p_resp.status_code == 200
    labor = next(p for p in p_resp.json()["pillars"] if p["key"] == "LABOR")
    claims_bundle = next(b for b in labor["bundles"] if b["key"] == "INITIAL_JOBLESS_CLAIMS_RELEASE")
    assert claims_bundle["components"][0]["placeholder"] == "mis. 190K"


def test_audit_holiday_utc_dedup_live_watch_mismatch_and_workflows() -> None:
    """Audit v2.4.1: dedup Biquote UTC-midnight holiday, requested_bundle_matched, & workflow harden."""
    from data_fetcher import (
        BiquoteProvider,
        enrich_schedule_with_forexfactory,
        get_holiday_calendar_date,
        group_events_by_timestamp,
    )
    from models import CalendarEvent, ScheduleFetchResult

    # 1. Biquote 2027-01-01T00:00:00Z + FF 2027-01-01T08:00:00-05:00 harus dedup di 2027-01-01 (BUKAN 2026-12-31!)
    with tempfile.TemporaryDirectory() as tmp_dir:
        bq = BiquoteProvider(Path(tmp_dir) / "bq.json")
        ff = ForexFactoryProvider(Path(tmp_dir) / "ff.json")
        ref_utc = datetime(2026, 12, 30, 7, 45, 0, tzinfo=TZ_UTC)

        bq_evts, bq_hols = bq._parse_rows(
            [
                {
                    "id": "bq-ny",
                    "time": "2027-01-01T00:00:00Z",
                    "countryCode": "US",
                    "currency": "USD",
                    "name": "New Year's Day",
                    "type": "holiday",
                    "importance": "none",
                }
            ]
        )
        ff_evts, ff_hols = ff._parse_ff_events(
            [
                {
                    "title": "Bank Holiday",
                    "country": "USD",
                    "date": "2027-01-01T08:00:00-05:00",
                    "impact": "Holiday",
                }
            ]
        )
        bq_sched = ScheduleFetchResult(
            provider="biquote",
            events=bq_evts,
            groups=group_events_by_timestamp(bq_evts),
            from_cache=False,
            is_stale_cache=False,
            fetched_at_utc=ref_utc,
            bank_holidays=bq_hols,
        )
        ff_sched = ScheduleFetchResult(
            provider="forexfactory",
            events=ff_evts,
            groups=group_events_by_timestamp(ff_evts),
            from_cache=False,
            is_stale_cache=False,
            fetched_at_utc=ref_utc,
            bank_holidays=ff_hols,
        )
        merged = enrich_schedule_with_forexfactory(bq_sched, ff_sched, reference_utc=ref_utc)
        assert merged.thin_liquidity_detected is True
        usd_hols = [h for h in merged.detected_holidays if h.country == "USD"]
        assert len(usd_hols) == 1
        assert get_holiday_calendar_date(usd_hols[0]).isoformat() == "2027-01-01"
        assert "2026-12-31" not in (merged.thin_liquidity_alert or "")

    # 2. GET /api/live-watch?bundle_key=CPI_BUNDLE saat hanya Claims terjadwal -> requested_bundle_matched=False
    client = TestClient(fastapi_app)
    now_dt = datetime(2026, 12, 30, 8, 0, 0, tzinfo=TZ_UTC)
    claims_ts = datetime(2026, 12, 31, 13, 30, 0, tzinfo=TZ_UTC)
    claims_evt = CalendarEvent(
        event_id="audit-claims",
        title="Initial Jobless Claims",
        country="USD",
        impact="High",
        timestamp_utc=claims_ts,
        timestamp_et=format_et(claims_ts),
        timestamp_wib=format_wib(claims_ts),
        forecast_raw="188K",
        previous_raw="181K",
        actual_raw="",
        forecast=Decimal("188"),
        previous=Decimal("181"),
        actual=None,
        indicator_key="INITIAL_JOBLESS_CLAIMS",
        bundle_key="INITIAL_JOBLESS_CLAIMS_RELEASE",
        provider="biquote",
        category=EventCategory.NUMERIC_BUNDLE,
        xau_impact_label="TINGGI",
    )
    sched_claims = ScheduleFetchResult(
        provider="biquote",
        events=(claims_evt,),
        groups=group_events_by_timestamp((claims_evt,)),
        from_cache=True,
        is_stale_cache=False,
        fetched_at_utc=now_dt,
    )
    with patch("api.index.now_utc", return_value=now_dt), patch(
        "api.index.fetch_live_enriched_schedule", return_value=sched_claims
    ):
        r_mismatch = client.get("/api/live-watch", params={"bundle_key": "CPI_BUNDLE"})
        assert r_mismatch.status_code == 200
        dm = r_mismatch.json()
        assert dm["requested_bundle_matched"] is False
        assert dm["numeric_target"]["primary_bundle_key"] == "INITIAL_JOBLESS_CLAIMS_RELEASE"

        r_match = client.get("/api/live-watch", params={"bundle_key": "INITIAL_JOBLESS_CLAIMS_RELEASE"})
        assert r_match.status_code == 200
        assert r_match.json()["requested_bundle_matched"] is True

    # 3. Validasi workflow GitHub Actions tidak hard-fail karena VERCEL_APP_URL kosong & punya retry
    wf_dir = Path(__file__).resolve().parent / ".github" / "workflows"
    for wf_name in ("telegram-morning-briefing.yml", "telegram-news-watcher.yml"):
        txt = (wf_dir / wf_name).read_text(encoding="utf-8")
        assert "https://news-analys.vercel.app" in txt
        assert "--retry 2" in txt
        assert 'EVENT_NAME: ${{ github.event_name }}' in txt
        assert "Secret VERCEL_APP_URL belum diatur" not in txt


# ==============================================================================
# Runner Simulasi Visual Interaktif (`python test_simulation.py`)
# ==============================================================================
def run_visual_simulation() -> int:
    """Jalankan seluruh 42 suite verifikasi dan tampilkan contoh dashboard Bahasa Indonesia."""
    console = Console()
    console.print(Rule("[bold cyan]Sistem Analisis Berita XAUUSD — Verifikasi & Simulasi[/bold cyan]"))

    test_ppi_scenarios_bullish_bearish_and_conflict()
    test_exact_decimal_ieee754_boundary()
    test_zero_value_safety()
    test_inverse_polarity_indicators()
    test_nfp_two_tier_conflict_filter()
    test_additive_revision_and_opposing_warning()
    test_regime_asymmetry_geopolitical_risk()
    test_locale_unit_parser_and_plausibility()
    test_dst_conversion_html_escaping_and_secret_sanitization()
    test_single_indicator_ism_services_pmi()
    test_anomaly_zscore_cap_and_validation()
    test_dry_run_isolation_and_csv_schema()
    test_ff_mapping_stale_cache_fallback_and_concurrent_grouping()
    test_auto_poll_scoped_idempotency()
    test_biquote_free_provider_revisions_past_guard_and_filters()
    test_valid_signal_never_labeled_insignificant_in_asymmetric_regimes()
    test_xau_relevance_filter_qualitative_fomc_crude_and_chicago_pmi()
    test_cross_enrichment_biquote_and_forexfactory_and_dynamic_bypass()
    test_sensitive_bundle_nfp_extreme_opposing_revision_hard_conflict()
    test_cpi_recalibration_pce_yoy_and_defensive_multiplier_guardrail()
    test_thin_liquidity_regime_and_bank_holiday_auto_detection()
    test_cross_bundle_conflict_detection_for_concurrent_releases()
    test_non_usd_radar_currency_mapping_and_filters()
    test_fastapi_endpoints_and_pin_enforcement()
    test_vercel_readonly_filesystem_tmp_cache_and_memory_fallback()
    test_calculate_trigger_thresholds_exact_decimal_across_all_regimes()
    test_confluence_detection_high_confluence_and_maximum_surprise()
    test_api_pillars_thresholds_and_bank_holiday_all_day_label()
    test_cron_endpoints_auth_503_401_and_bearer()
    test_cron_morning_briefing_content_escape_and_holiday_banner()
    test_cron_news_watcher_pre_release_windows_and_dedup()
    test_cron_news_watcher_post_release_autoscore_and_serentak()
    test_conflict_post_15m_guidance_and_cron_secret_redaction()
    test_live_watch_waiting_and_armed_states_return_thresholds()
    test_live_watch_actual_ready_single_and_simultaneous_autoscore()
    test_live_watch_qualitative_fomc_returns_qualitative_only()
    test_fetch_live_enriched_schedule_rate_limit_guard_10s()
    test_leading_indicators_auto_exact_decimal_classification()
    test_live_watch_decouples_qualitative_alert_and_numeric_target()
    test_thin_liquidity_48h_lookahead_new_year_holiday()
    test_bundles_include_realistic_per_indicator_placeholders()
    test_audit_holiday_utc_dedup_live_watch_mismatch_and_workflows()

    ppi_bull, ppi_bear, ppi_conflict = _evaluate_ppi_scenarios()
    nfp_conflict, nfp_soft_div, _ = _evaluate_nfp_conflict_scenarios()
    geo_pos, geo_neg = _evaluate_regime_asymmetry_scenarios()

    console.print("[bold green]SELURUH 42 SUITE VERIFIKASI LOLOS TANPA ERROR.[/bold green]\n")

    showcase = [
        ("Skenario 1A: PPI AS — Bullish XAUUSD (BUY)", ppi_bull),
        ("Skenario 1B: PPI AS — Bearish XAUUSD (SELL)", ppi_bear),
        ("Skenario 1C: PPI AS — Konflik / Campuran (Tunggu 15 Menit)", ppi_conflict),
        ("Skenario 5A: NFP AS — Konflik Keras (NFP Panas + Pengangguran Naik)", nfp_conflict),
        ("Skenario 5B: NFP AS — Divergensi Minor Lunak (AHE Dingin)", nfp_soft_div),
        ("Skenario 7A: RISIKO GEOPOLITIK (+0.65 -> TIDAK ENTRY)", geo_pos),
        ("Skenario 7B: RISIKO GEOPOLITIK (-0.65 -> BULLISH VALID)", geo_neg),
    ]
    for title, result in showcase:
        console.print(Rule(f"[bold white]{title}[/bold white]"))
        render_terminal_dashboard(result, console=console, dry_run=True)

    return 0


if __name__ == "__main__":
    sys.exit(run_visual_simulation())
