"""Konfigurasi, konstanta kuantitatif, aturan regime, registri indikator, dan paket rilis."""

from __future__ import annotations

import os
import tempfile
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from models import (
    AppSettings,
    CalendarProviderType,
    IndicatorSpec,
    MarketRegime,
    NonUsdCurrencySpec,
    RegimeRule,
    ReleaseBundleSpec,
    UnitType,
)

IS_VERCEL: bool = bool(os.getenv("VERCEL"))

# ==============================================================================
# Konstanta Kuantitatif (Aritmatika Decimal Presisi Penuh)
# ==============================================================================
Z_SCORE_CAP: Decimal = Decimal("5.00")
REVISION_WEIGHT: Decimal = Decimal("0.15")
REVISION_CONTRIBUTION_CAP: Decimal = Decimal("0.75")
REVISION_WARNING_Z: Decimal = Decimal("1.00")

# Parameter sensitivitas revisi untuk paket berisiko revisi tinggi (NFP & Retail Sales)
SENSITIVE_REVISION_WEIGHT: Decimal = Decimal("0.25")
SENSITIVE_REVISION_CONTRIBUTION_CAP: Decimal = Decimal("1.00")
SENSITIVE_REVISION_HARD_CONFLICT_Z: Decimal = Decimal("1.50")

MAJOR_WEIGHT_THRESHOLD: Decimal = Decimal("0.20")
MAJOR_CONFLICT_Z: Decimal = Decimal("0.50")
MINOR_DIVERGENCE_Z: Decimal = Decimal("0.75")
MINOR_EXTREME_CONFLICT_Z: Decimal = Decimal("1.50")
CROSS_BUNDLE_CONFLICT_Z: Decimal = Decimal("0.50")

MAGNITUDE_MODERATE_MIN: Decimal = Decimal("0.50")
MAGNITUDE_STRONG_MIN: Decimal = Decimal("1.25")
MAGNITUDE_EXTREME_MIN: Decimal = Decimal("2.00")

MACRO_MULTIPLIER_MIN: Decimal = Decimal("0.5")
MACRO_MULTIPLIER_MAX: Decimal = Decimal("2.0")
MACRO_MULTIPLIER_DEFAULT: Decimal = Decimal("1.0")

# Regime defensif yang membatasi MACRO_MULTIPLIER <= 1.00 secara default
DEFENSIVE_REGIMES: frozenset[MarketRegime] = frozenset(
    {MarketRegime.GEOPOLITICAL_RISK, MarketRegime.THIN_LIQUIDITY}
)

FF_CALENDAR_URL: str = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FF_CACHE_TTL_SECONDS: int = 20 * 60  # Cache 20 menit untuk menghindari HTTP 429

BIQUOTE_CALENDAR_URL: str = "https://biquote.io/api/calendar"
BIQUOTE_CACHE_TTL_SECONDS: int = 10 * 60  # Cache jadwal 10 menit (live tanpa cache saat --poll)
DYNAMIC_BYPASS_PRE_RELEASE_SECONDS: int = 30 * 60  # Bypass otomatis T-30 menit sebelum Tier 1
DYNAMIC_BYPASS_POST_RELEASE_SECONDS: int = 5 * 60  # Jendela aktif s/d T+5 menit
DYNAMIC_BYPASS_MIN_COOLDOWN_SECONDS: int = 60  # Rate-limit guard minimal 60 detik antar refresh

# Filter relevansi XAUUSD & deteksi event kualitatif / libur bank
QUALITATIVE_XAU_KEYWORDS: tuple[str, ...] = (
    "fomc meeting minutes",
    "fomc press conference",
    "fomc statement",
    "summary of economic projections",
    "federal funds rate",
    "fed chair powell",
    "powell speaks",
    "fomc",
)

IGNORED_NON_XAU_KEYWORDS: tuple[str, ...] = (
    "crude oil",
    "eia crude",
    "natural gas",
    "api weekly",
    "gasoline stocks",
    "distillate",
    "baker hughes",
)

SECONDARY_REGIONAL_PMI_KEYWORDS: tuple[str, ...] = (
    "chicago pmi",
    "mni chicago",
    "chicago business barometer",
    "empire state",
    "philly fed",
    "philadelphia fed",
    "richmond fed",
    "dallas fed",
    "kansas city fed",
)

MAJOR_HOLIDAY_CURRENCIES: frozenset[str] = frozenset({"USD", "EUR", "GBP", "JPY"})
BANK_HOLIDAY_KEYWORDS: tuple[str, ...] = ("bank holiday", "market holiday")

# ==============================================================================
# Radar Berita Non-USD (Read-Only Volatility Awareness — Tanpa Z-Score)
# ==============================================================================
NON_USD_RADAR_CURRENCIES: dict[str, NonUsdCurrencySpec] = {
    "EUR": NonUsdCurrencySpec(
        currency="EUR",
        affected_pairs=("EURUSD", "EURJPY", "EURGBP", "EURCHF"),
        xauusd_indirect_effect="Tidak Langsung (Sedang) — Bobot DXY ~57,6%",
    ),
    "GBP": NonUsdCurrencySpec(
        currency="GBP",
        affected_pairs=("GBPUSD", "GBPJPY", "EURGBP"),
        xauusd_indirect_effect="Tidak Langsung (Kecil–Sedang) — Bobot DXY ~11,9%",
    ),
    "JPY": NonUsdCurrencySpec(
        currency="JPY",
        affected_pairs=("USDJPY", "EURJPY", "GBPJPY", "AUDJPY"),
        xauusd_indirect_effect="Tidak Langsung (Sedang) — Bobot DXY ~13,6% & Safe-Haven",
    ),
    "CNY": NonUsdCurrencySpec(
        currency="CNY",
        affected_pairs=("AUDUSD", "NZDUSD", "USDCNH", "XAUUSD"),
        xauusd_indirect_effect="Sedang (Sesi Asia) — Permintaan Emas Fisik & Sentimen Risiko",
    ),
    "AUD": NonUsdCurrencySpec(
        currency="AUD",
        affected_pairs=("AUDUSD", "AUDJPY"),
        xauusd_indirect_effect="Minimal",
    ),
    "CAD": NonUsdCurrencySpec(
        currency="CAD",
        affected_pairs=("USDCAD", "CADJPY"),
        xauusd_indirect_effect="Minimal",
    ),
    "CHF": NonUsdCurrencySpec(
        currency="CHF",
        affected_pairs=("USDCHF", "EURCHF"),
        xauusd_indirect_effect="Kecil — Aliran Safe-Haven",
    ),
}

PRE_EXECUTION_CHECKLIST: tuple[str, ...] = (
    "[ ] Arah DXY Terkonfirmasi",
    "[ ] Yield US10Y Searah",
    "[ ] Spread Broker Sudah Normal",
    "[ ] Penutupan Candle M5 Terverifikasi",
)

# ==============================================================================
# Aturan Regime Makro Aktif (Digunakan Langsung di Mesin Penilaian)
# ==============================================================================
REGIME_RULES: dict[MarketRegime, RegimeRule] = {
    MarketRegime.NORMAL: RegimeRule(
        regime=MarketRegime.NORMAL,
        bearish_threshold=Decimal("0.50"),
        bullish_threshold=Decimal("0.50"),
        note="Regime standar simetris (syarat SELL dan BUY seimbang).",
    ),
    MarketRegime.GEOPOLITICAL_RISK: RegimeRule(
        regime=MarketRegime.GEOPOLITICAL_RISK,
        bearish_threshold=Decimal("0.85"),
        bullish_threshold=Decimal("0.50"),
        note="Minat safe-haven emas aktif: syarat SELL lebih ketat; pastikan DXY & US10Y melonjak.",
    ),
    MarketRegime.HAWKISH_FED: RegimeRule(
        regime=MarketRegime.HAWKISH_FED,
        bearish_threshold=Decimal("0.45"),
        bullish_threshold=Decimal("0.60"),
        note="Pasar siap suku bunga tinggi lebih lama: reaksi penguatan USD lebih tajam saat data panas.",
    ),
    MarketRegime.DOVISH_FED: RegimeRule(
        regime=MarketRegime.DOVISH_FED,
        bearish_threshold=Decimal("0.60"),
        bullish_threshold=Decimal("0.45"),
        note="Pasar siap pemangkasan suku bunga: emas melesat lebih cepat saat data AS melemah.",
    ),
    MarketRegime.THIN_LIQUIDITY: RegimeRule(
        regime=MarketRegime.THIN_LIQUIDITY,
        bearish_threshold=Decimal("0.90"),
        bullish_threshold=Decimal("0.90"),
        note="Likuiditas tipis (libur bank/akhir tahun): spread melebar, rawan slippage & whipsaw — wajib kejutan >= +/-0.90.",
    ),
}

# ==============================================================================
# Registri Indikator Ekonomi AS Berdampak Tinggi (17 Indikator)
# ==============================================================================
INDICATORS: dict[str, IndicatorSpec] = {
    # --- Inflasi (polarity = +1, PERCENT) ---
    "CORE_CPI_MOM": IndicatorSpec(
        key="CORE_CPI_MOM",
        display_name="Core CPI m/m",
        category="Inflasi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.10"),
        polarity=1,
        plausible_min=Decimal("-1.5"),
        plausible_max=Decimal("2.0"),
        ff_title_patterns=("core cpi m/m", "core consumer price index m/m"),
        exclude_substrings=("n.s.a.", "median", "cleveland", "trimmed"),
    ),
    "HEADLINE_CPI_MOM": IndicatorSpec(
        key="HEADLINE_CPI_MOM",
        display_name="Headline CPI m/m",
        category="Inflasi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.10"),
        polarity=1,
        plausible_min=Decimal("-2.0"),
        plausible_max=Decimal("2.5"),
        ff_title_patterns=("cpi m/m", "consumer price index m/m"),
        exclude_substrings=("core", "n.s.a.", "median", "cleveland", "trimmed"),
    ),
    "CORE_CPI_YOY": IndicatorSpec(
        key="CORE_CPI_YOY",
        display_name="Core CPI y/y",
        category="Inflasi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.10"),
        polarity=1,
        plausible_min=Decimal("-2.0"),
        plausible_max=Decimal("12.0"),
        ff_title_patterns=("core cpi y/y", "core consumer price index y/y"),
        exclude_substrings=("n.s.a.", "median", "cleveland", "trimmed"),
    ),
    "HEADLINE_CPI_YOY": IndicatorSpec(
        key="HEADLINE_CPI_YOY",
        display_name="Headline CPI y/y",
        category="Inflasi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.10"),
        polarity=1,
        plausible_min=Decimal("-3.0"),
        plausible_max=Decimal("15.0"),
        ff_title_patterns=("cpi y/y", "consumer price index y/y"),
        exclude_substrings=("core", "n.s.a.", "median", "cleveland", "trimmed"),
    ),
    "CORE_PPI_MOM": IndicatorSpec(
        key="CORE_PPI_MOM",
        display_name="Core PPI m/m",
        category="Inflasi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.20"),
        polarity=1,
        plausible_min=Decimal("-2.5"),
        plausible_max=Decimal("2.5"),
        ff_title_patterns=("core ppi m/m", "core producer price index m/m"),
    ),
    "HEADLINE_PPI_MOM": IndicatorSpec(
        key="HEADLINE_PPI_MOM",
        display_name="Headline PPI m/m",
        category="Inflasi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.25"),
        polarity=1,
        plausible_min=Decimal("-3.0"),
        plausible_max=Decimal("3.0"),
        ff_title_patterns=("ppi m/m", "producer price index m/m"),
        exclude_substrings=("core",),
    ),
    "CORE_PCE_MOM": IndicatorSpec(
        key="CORE_PCE_MOM",
        display_name="Core PCE m/m",
        category="Inflasi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.10"),
        polarity=1,
        plausible_min=Decimal("-1.5"),
        plausible_max=Decimal("2.0"),
        ff_title_patterns=("core pce price index m/m", "core pce m/m"),
    ),
    "HEADLINE_PCE_MOM": IndicatorSpec(
        key="HEADLINE_PCE_MOM",
        display_name="Headline PCE m/m",
        category="Inflasi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.10"),
        polarity=1,
        plausible_min=Decimal("-2.0"),
        plausible_max=Decimal("2.5"),
        ff_title_patterns=("pce price index m/m", "pce m/m"),
        exclude_substrings=("core", "real", "trimmed"),
    ),
    "CORE_PCE_YOY": IndicatorSpec(
        key="CORE_PCE_YOY",
        display_name="Core PCE y/y",
        category="Inflasi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.10"),
        polarity=1,
        plausible_min=Decimal("-2.0"),
        plausible_max=Decimal("10.0"),
        ff_title_patterns=("core pce price index y/y", "core pce y/y"),
        exclude_substrings=("real", "trimmed"),
    ),
    "HEADLINE_PCE_YOY": IndicatorSpec(
        key="HEADLINE_PCE_YOY",
        display_name="Headline PCE y/y",
        category="Inflasi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.10"),
        polarity=1,
        plausible_min=Decimal("-3.0"),
        plausible_max=Decimal("12.0"),
        ff_title_patterns=("pce price index y/y", "pce y/y"),
        exclude_substrings=("core", "real", "trimmed"),
    ),
    # --- Ketenagakerjaan ---
    "NFP": IndicatorSpec(
        key="NFP",
        display_name="Non-Farm Payrolls (NFP)",
        category="Ketenagakerjaan",
        canonical_unit=UnitType.THOUSANDS,
        historical_std_dev=Decimal("65.0"),
        polarity=1,
        plausible_min=Decimal("-1500.0"),
        plausible_max=Decimal("1500.0"),
        ff_title_patterns=(
            "non-farm employment change",
            "nonfarm payrolls",
            "non-farm payrolls",
        ),
        exclude_substrings=("adp", "private", "government", "manufacturing"),
    ),
    "UNEMPLOYMENT_RATE": IndicatorSpec(
        key="UNEMPLOYMENT_RATE",
        display_name="Unemployment Rate",
        category="Ketenagakerjaan",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.10"),
        polarity=-1,
        plausible_min=Decimal("2.0"),
        plausible_max=Decimal("15.0"),
        ff_title_patterns=("unemployment rate",),
        exclude_substrings=("u6", "u-6"),
    ),
    "AVG_HOURLY_EARNINGS_MOM": IndicatorSpec(
        key="AVG_HOURLY_EARNINGS_MOM",
        display_name="Average Hourly Earnings m/m",
        category="Ketenagakerjaan",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.10"),
        polarity=1,
        plausible_min=Decimal("-1.5"),
        plausible_max=Decimal("2.0"),
        ff_title_patterns=("average hourly earnings m/m",),
    ),
    "INITIAL_JOBLESS_CLAIMS": IndicatorSpec(
        key="INITIAL_JOBLESS_CLAIMS",
        display_name="Initial Jobless Claims",
        category="Ketenagakerjaan",
        canonical_unit=UnitType.THOUSANDS,
        historical_std_dev=Decimal("12.0"),
        polarity=-1,
        plausible_min=Decimal("100.0"),
        plausible_max=Decimal("1500.0"),
        ff_title_patterns=("unemployment claims", "initial jobless claims"),
        exclude_substrings=("continuing", "4-week"),
    ),
    # --- Pertumbuhan & Konsumsi (polarity = +1) ---
    "CORE_RETAIL_SALES_MOM": IndicatorSpec(
        key="CORE_RETAIL_SALES_MOM",
        display_name="Core Retail Sales m/m",
        category="Pertumbuhan & Konsumsi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.35"),
        polarity=1,
        plausible_min=Decimal("-5.0"),
        plausible_max=Decimal("5.0"),
        ff_title_patterns=("core retail sales m/m",),
    ),
    "RETAIL_SALES_MOM": IndicatorSpec(
        key="RETAIL_SALES_MOM",
        display_name="Retail Sales m/m",
        category="Pertumbuhan & Konsumsi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.40"),
        polarity=1,
        plausible_min=Decimal("-6.0"),
        plausible_max=Decimal("6.0"),
        ff_title_patterns=("retail sales m/m",),
        exclude_substrings=("core",),
    ),
    "GDP_QOQ": IndicatorSpec(
        key="GDP_QOQ",
        display_name="GDP q/q",
        category="Pertumbuhan & Konsumsi",
        canonical_unit=UnitType.PERCENT,
        historical_std_dev=Decimal("0.30"),
        polarity=1,
        plausible_min=Decimal("-10.0"),
        plausible_max=Decimal("12.0"),
        ff_title_patterns=(
            "advance gdp q/q",
            "prelim gdp q/q",
            "final gdp q/q",
            "gdp q/q",
        ),
        exclude_substrings=("price index", "deflator"),
    ),
    "ISM_MFG_PMI": IndicatorSpec(
        key="ISM_MFG_PMI",
        display_name="ISM Manufacturing PMI",
        category="Pertumbuhan & Konsumsi",
        canonical_unit=UnitType.INDEX,
        historical_std_dev=Decimal("1.20"),
        polarity=1,
        plausible_min=Decimal("30.0"),
        plausible_max=Decimal("75.0"),
        ff_title_patterns=("ism manufacturing pmi",),
        exclude_substrings=("prices", "employment", "new orders"),
    ),
    "ISM_SERVICES_PMI": IndicatorSpec(
        key="ISM_SERVICES_PMI",
        display_name="ISM Services PMI",
        category="Pertumbuhan & Konsumsi",
        canonical_unit=UnitType.INDEX,
        historical_std_dev=Decimal("1.50"),
        polarity=1,
        plausible_min=Decimal("30.0"),
        plausible_max=Decimal("75.0"),
        ff_title_patterns=("ism services pmi", "ism non-manufacturing pmi"),
        exclude_substrings=("prices", "employment", "new orders"),
    ),
}

# ==============================================================================
# Paket Rilis Berita (Total Bobot Primer WAJIB Persis Decimal("1.00"))
# ==============================================================================
RELEASE_BUNDLES: dict[str, ReleaseBundleSpec] = {
    "CPI_BUNDLE": ReleaseBundleSpec(
        key="CPI_BUNDLE",
        display_name="Paket Inflasi CPI AS",
        weights={
            "CORE_CPI_MOM": Decimal("0.58"),
            "HEADLINE_CPI_MOM": Decimal("0.18"),
            "CORE_CPI_YOY": Decimal("0.14"),
            "HEADLINE_CPI_YOY": Decimal("0.10"),
        },
        primary_revision_indicator="CORE_CPI_MOM",
    ),
    "PPI_BUNDLE": ReleaseBundleSpec(
        key="PPI_BUNDLE",
        display_name="Paket Inflasi PPI AS",
        weights={
            "CORE_PPI_MOM": Decimal("0.70"),
            "HEADLINE_PPI_MOM": Decimal("0.30"),
        },
        primary_revision_indicator="CORE_PPI_MOM",
    ),
    "PCE_BUNDLE": ReleaseBundleSpec(
        key="PCE_BUNDLE",
        display_name="Paket Inflasi PCE AS",
        weights={
            "CORE_PCE_MOM": Decimal("0.55"),
            "HEADLINE_PCE_MOM": Decimal("0.20"),
            "CORE_PCE_YOY": Decimal("0.15"),
            "HEADLINE_PCE_YOY": Decimal("0.10"),
        },
        primary_revision_indicator="CORE_PCE_MOM",
    ),
    "RETAIL_SALES_BUNDLE": ReleaseBundleSpec(
        key="RETAIL_SALES_BUNDLE",
        display_name="Paket Retail Sales AS",
        weights={
            "CORE_RETAIL_SALES_MOM": Decimal("0.65"),
            "RETAIL_SALES_MOM": Decimal("0.35"),
        },
        primary_revision_indicator="CORE_RETAIL_SALES_MOM",
        revision_weight=SENSITIVE_REVISION_WEIGHT,
        revision_contribution_cap=SENSITIVE_REVISION_CONTRIBUTION_CAP,
        revision_hard_conflict_z=SENSITIVE_REVISION_HARD_CONFLICT_Z,
    ),
    "NFP_BUNDLE": ReleaseBundleSpec(
        key="NFP_BUNDLE",
        display_name="Paket Tenaga Kerja NFP AS",
        weights={
            "NFP": Decimal("0.50"),
            "UNEMPLOYMENT_RATE": Decimal("0.33"),
            "AVG_HOURLY_EARNINGS_MOM": Decimal("0.17"),
        },
        primary_revision_indicator="NFP",
        revision_weight=SENSITIVE_REVISION_WEIGHT,
        revision_contribution_cap=SENSITIVE_REVISION_CONTRIBUTION_CAP,
        revision_hard_conflict_z=SENSITIVE_REVISION_HARD_CONFLICT_Z,
    ),
    "GDP_QOQ_RELEASE": ReleaseBundleSpec(
        key="GDP_QOQ_RELEASE",
        display_name="GDP q/q AS (Rilis Tunggal)",
        weights={"GDP_QOQ": Decimal("1.00")},
        primary_revision_indicator="GDP_QOQ",
        is_single_release=True,
    ),
    "ISM_MFG_PMI_RELEASE": ReleaseBundleSpec(
        key="ISM_MFG_PMI_RELEASE",
        display_name="ISM Manufacturing PMI AS (Rilis Tunggal)",
        weights={"ISM_MFG_PMI": Decimal("1.00")},
        primary_revision_indicator="ISM_MFG_PMI",
        is_single_release=True,
    ),
    "ISM_SERVICES_PMI_RELEASE": ReleaseBundleSpec(
        key="ISM_SERVICES_PMI_RELEASE",
        display_name="ISM Services PMI AS (Rilis Tunggal)",
        weights={"ISM_SERVICES_PMI": Decimal("1.00")},
        primary_revision_indicator="ISM_SERVICES_PMI",
        is_single_release=True,
    ),
    "INITIAL_JOBLESS_CLAIMS_RELEASE": ReleaseBundleSpec(
        key="INITIAL_JOBLESS_CLAIMS_RELEASE",
        display_name="Initial Jobless Claims AS (Rilis Tunggal)",
        weights={"INITIAL_JOBLESS_CLAIMS": Decimal("1.00")},
        primary_revision_indicator="INITIAL_JOBLESS_CLAIMS",
        is_single_release=True,
    ),
}

# Label pendek paket untuk tabel jadwal 80 kolom yang ringkas
BUNDLE_SHORT_LABELS: dict[str, str] = {
    "CPI_BUNDLE": "CPI",
    "PPI_BUNDLE": "PPI",
    "PCE_BUNDLE": "PCE",
    "RETAIL_SALES_BUNDLE": "RETAIL",
    "NFP_BUNDLE": "NFP",
    "GDP_QOQ_RELEASE": "GDP",
    "ISM_MFG_PMI_RELEASE": "ISM-MFG",
    "ISM_SERVICES_PMI_RELEASE": "ISM-SRV",
    "INITIAL_JOBLESS_CLAIMS_RELEASE": "CLAIMS",
    "FOMC_FED": "FOMC/FED",
    "BANK_HOLIDAY": "LIBUR",
}

# Pemetaan balik indicator_key -> bundle_key kanonis
INDICATOR_TO_BUNDLE: dict[str, str] = {}
for _bundle_key, _bundle in RELEASE_BUNDLES.items():
    for _ind_key in _bundle.weights:
        INDICATOR_TO_BUNDLE[_ind_key] = _bundle_key


def _verify_static_registries() -> None:
    """Validasi invarian registri indikator dan bobot paket saat modul diimpor."""
    for key, spec in INDICATORS.items():
        if spec.key != key:
            raise ValueError(f"Kunci indikator tidak cocok: {key} != {spec.key}")
        if spec.historical_std_dev <= Decimal("0"):
            raise ValueError(f"historical_std_dev indikator {key} harus > 0")
        if spec.polarity not in (1, -1):
            raise ValueError(f"Polaritas indikator {key} harus +1 atau -1")
        if spec.plausible_min >= spec.plausible_max:
            raise ValueError(f"Batas wajar indikator {key} terbalik")

    for bundle_key, bundle in RELEASE_BUNDLES.items():
        if bundle.key != bundle_key:
            raise ValueError(f"Kunci paket tidak cocok: {bundle_key} != {bundle.key}")
        weight_sum = sum(bundle.weights.values(), Decimal("0"))
        if weight_sum != Decimal("1.00"):
            raise ValueError(
                f"Total bobot primer paket {bundle_key} = {weight_sum}, wajib persis 1.00"
            )
        for ind_key in bundle.weights:
            if ind_key not in INDICATORS:
                raise ValueError(f"Paket {bundle_key} merujuk indikator tak dikenal: {ind_key}")
        if bundle.primary_revision_indicator not in bundle.weights:
            raise ValueError(
                f"Indikator revisi utama paket {bundle_key} "
                f"({bundle.primary_revision_indicator}) tidak ada dalam bobot paket"
            )


_verify_static_registries()


def make_single_release_bundle(indicator_key: str) -> ReleaseBundleSpec:
    """Bangun paket rilis tunggal berbobot 1.00 untuk indikator terdaftar mana pun."""
    if indicator_key not in INDICATORS:
        raise KeyError(f"Indikator tidak dikenal: '{indicator_key}'")
    spec = INDICATORS[indicator_key]
    return ReleaseBundleSpec(
        key=f"SINGLE_RELEASE:{indicator_key}",
        display_name=f"{spec.display_name} (Rilis Tunggal)",
        weights={indicator_key: Decimal("1.00")},
        primary_revision_indicator=indicator_key,
        is_single_release=True,
    )


def resolve_bundle(bundle_or_indicator_key: str) -> ReleaseBundleSpec:
    """Cari paket dari nama RELEASE_BUNDLES, alias singkat, atau kunci indikator tunggal."""
    key = bundle_or_indicator_key.strip().upper()
    if key in RELEASE_BUNDLES:
        return RELEASE_BUNDLES[key]
    # Izinkan alias pendek ramah pengguna seperti "CPI", "PPI", "NFP", "RETAIL", "GDP"
    short_aliases = {
        "CPI": "CPI_BUNDLE",
        "PPI": "PPI_BUNDLE",
        "PCE": "PCE_BUNDLE",
        "RETAIL": "RETAIL_SALES_BUNDLE",
        "RETAIL_SALES": "RETAIL_SALES_BUNDLE",
        "NFP": "NFP_BUNDLE",
        "GDP": "GDP_QOQ_RELEASE",
        "ISM_MFG": "ISM_MFG_PMI_RELEASE",
        "ISM_SERVICES": "ISM_SERVICES_PMI_RELEASE",
        "CLAIMS": "INITIAL_JOBLESS_CLAIMS_RELEASE",
        "JOBLESS": "INITIAL_JOBLESS_CLAIMS_RELEASE",
    }
    if key in short_aliases:
        return RELEASE_BUNDLES[short_aliases[key]]
    if key.startswith("SINGLE_RELEASE:"):
        ind_key = key.split(":", 1)[1]
        return make_single_release_bundle(ind_key)
    if key in INDICATORS:
        return make_single_release_bundle(key)
    raise KeyError(f"Paket atau indikator tidak dikenal: '{bundle_or_indicator_key}'")


def validate_macro_multiplier(
    raw_value: str | Decimal,
    *,
    clamp: bool = False,
) -> tuple[Decimal, Optional[str]]:
    """Parse dan validasi/clamp MACRO_MULTIPLIER ketat dalam [0.5, 2.0] (mendukung koma ID)."""
    try:
        if isinstance(raw_value, Decimal):
            dec_val = raw_value
        else:
            cleaned = str(raw_value).strip()
            # Dukung koma desimal gaya Indonesia, mis. "1,25" -> "1.25"
            if "," in cleaned and "." not in cleaned and cleaned.count(",") == 1:
                cleaned = cleaned.replace(",", ".")
            dec_val = Decimal(cleaned)
    except (InvalidOperation, ValueError) as exc:
        if clamp:
            return (
                MACRO_MULTIPLIER_DEFAULT,
                f"MACRO_MULTIPLIER '{raw_value}' tidak valid; digunakan default {MACRO_MULTIPLIER_DEFAULT}.",
            )
        raise ValueError(
            f"Pengali Makro '{raw_value}' tidak valid. Masukkan angka antara "
            f"{MACRO_MULTIPLIER_MIN} sampai {MACRO_MULTIPLIER_MAX}."
        ) from exc

    if dec_val.is_nan() or dec_val.is_infinite():
        if clamp:
            return (
                MACRO_MULTIPLIER_DEFAULT,
                f"MACRO_MULTIPLIER '{raw_value}' bukan angka berhingga; digunakan default {MACRO_MULTIPLIER_DEFAULT}.",
            )
        raise ValueError("Pengali Makro harus berupa angka berhingga.")

    if dec_val < MACRO_MULTIPLIER_MIN:
        if clamp:
            return (
                MACRO_MULTIPLIER_MIN,
                f"MACRO_MULTIPLIER {dec_val} di bawah {MACRO_MULTIPLIER_MIN}; dibatasi ke {MACRO_MULTIPLIER_MIN}.",
            )
        raise ValueError(
            f"Pengali Makro {dec_val} lebih kecil dari batas minimum {MACRO_MULTIPLIER_MIN}."
        )

    if dec_val > MACRO_MULTIPLIER_MAX:
        if clamp:
            return (
                MACRO_MULTIPLIER_MAX,
                f"MACRO_MULTIPLIER {dec_val} melebihi {MACRO_MULTIPLIER_MAX}; dibatasi ke {MACRO_MULTIPLIER_MAX}.",
            )
        raise ValueError(
            f"Pengali Makro {dec_val} melebihi batas maksimum {MACRO_MULTIPLIER_MAX}."
        )

    return dec_val, None


def _parse_bool_env(raw: Optional[str], default: bool) -> bool:
    """Parse variabel lingkungan boolean secara aman."""
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in ("1", "true", "yes", "ya", "on"):
        return True
    if normalized in ("0", "false", "no", "tidak", "off"):
        return False
    return default


def is_vercel_runtime() -> bool:
    """Deteksi apakah aplikasi berjalan di lingkungan Vercel Serverless (read-only FS)."""
    return bool(os.getenv("VERCEL"))


def ensure_runtime_dirs(base_dir: Path, *, vercel_mode: Optional[bool] = None) -> tuple[Path, Path, Path]:
    """Pastikan folder cache/, state/, dan logs/ tersedia (otomatis ke /tmp saat di Vercel)."""
    in_vercel = is_vercel_runtime() if vercel_mode is None else vercel_mode
    if in_vercel:
        # Di Linux/Vercel, tempfile.gettempdir() == '/tmp' -> '/tmp/xauusd_cache'
        runtime_root = Path(tempfile.gettempdir()) / "xauusd_cache"
    else:
        runtime_root = base_dir

    cache_dir = runtime_root / "cache"
    state_dir = runtime_root / "state"
    logs_dir = runtime_root / "logs"
    for directory in (cache_dir, state_dir, logs_dir):
        with suppress(OSError):
            directory.mkdir(parents=True, exist_ok=True)
    return cache_dir, state_dir, logs_dir


def load_settings(
    base_dir: Optional[Path] = None,
    env_file: Optional[Path] = None,
) -> AppSettings:
    """Muat dan validasi konfigurasi aplikasi dari file .env dan environment sistem."""
    resolved_base = (base_dir or Path(__file__).resolve().parent).resolve()
    dotenv_path = env_file or (resolved_base / ".env")
    if dotenv_path.exists():
        load_dotenv(dotenv_path=dotenv_path, override=False)

    in_vercel = is_vercel_runtime()
    cache_dir, state_dir, logs_dir = ensure_runtime_dirs(resolved_base, vercel_mode=in_vercel)
    warnings_list: list[str] = []

    telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    telegram_enabled = _parse_bool_env(os.getenv("TELEGRAM_ENABLED"), default=True)
    app_access_pin = os.getenv("APP_ACCESS_PIN", "").strip()

    raw_provider = os.getenv("CALENDAR_PROVIDER", "biquote").strip().lower()
    try:
        calendar_provider = CalendarProviderType(raw_provider)
    except ValueError:
        warnings_list.append(
            f"CALENDAR_PROVIDER '{raw_provider}' tidak dikenal; digunakan default 'biquote'."
        )
        calendar_provider = CalendarProviderType.BIQUOTE

    finnhub_api_key = os.getenv("FINNHUB_API_KEY", "").strip()
    tradingeconomics_api_key = os.getenv("TRADINGECONOMICS_API_KEY", "").strip()

    raw_multiplier = os.getenv("MACRO_MULTIPLIER", str(MACRO_MULTIPLIER_DEFAULT))
    macro_multiplier, mult_warning = validate_macro_multiplier(raw_multiplier, clamp=True)
    if mult_warning is not None:
        warnings_list.append(mult_warning)

    raw_regime = (
        os.getenv("MARKET_REGIME")
        or os.getenv("DEFAULT_REGIME")
        or MarketRegime.NORMAL.value
    ).strip().upper()
    try:
        market_regime = MarketRegime(raw_regime)
    except ValueError:
        warnings_list.append(
            f"MARKET_REGIME '{raw_regime}' tidak dikenal; digunakan default '{MarketRegime.NORMAL.value}'."
        )
        market_regime = MarketRegime.NORMAL

    return AppSettings(
        base_dir=resolved_base,
        cache_dir=cache_dir,
        state_dir=state_dir,
        logs_dir=logs_dir,
        journal_path=logs_dir / "news_journal.csv",
        processed_events_path=state_dir / "processed_events.json",
        ff_cache_path=cache_dir / "ff_calendar.json",
        biquote_cache_path=cache_dir / "biquote_calendar.json",
        telegram_bot_token=telegram_bot_token,
        telegram_chat_id=telegram_chat_id,
        telegram_enabled=telegram_enabled,
        calendar_provider=calendar_provider,
        finnhub_api_key=finnhub_api_key,
        tradingeconomics_api_key=tradingeconomics_api_key,
        macro_multiplier=macro_multiplier,
        market_regime=market_regime,
        app_access_pin=app_access_pin,
        is_vercel=in_vercel,
        config_warnings=tuple(warnings_list),
    )
