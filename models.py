"""Model data bertipe ketat (dataclasses & enums) untuk sistem analisis berita XAUUSD."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Optional


class UnitType(str, Enum):
    """Satuan pelaporan kanonis untuk indikator ekonomi."""

    PERCENT = "PERCENT"
    THOUSANDS = "THOUSANDS"
    INDEX = "INDEX"


class MarketRegime(str, Enum):
    """Regime makro yang mengatur ambang batas asimetris sinyal XAUUSD."""

    NORMAL = "NORMAL"
    HAWKISH_FED = "HAWKISH_FED"
    DOVISH_FED = "DOVISH_FED"
    GEOPOLITICAL_RISK = "GEOPOLITICAL_RISK"
    THIN_LIQUIDITY = "THIN_LIQUIDITY"

    @property
    def label_id(self) -> str:
        """Label ramah pengguna dalam Bahasa Indonesia."""
        labels = {
            MarketRegime.NORMAL: "NORMAL (Simetris)",
            MarketRegime.HAWKISH_FED: "HAWKISH FED (Suku Bunga Tinggi)",
            MarketRegime.DOVISH_FED: "DOVISH FED (Potensi Pangkas Bunga)",
            MarketRegime.GEOPOLITICAL_RISK: "RISIKO GEOPOLITIK (Safe-Haven Emas)",
            MarketRegime.THIN_LIQUIDITY: "LIKUIDITAS TIPIS (Libur Bank / Akhir Tahun)",
        }
        return labels[self]


class EventCategory(str, Enum):
    """Klasifikasi relevansi event kalender terhadap XAUUSD."""

    NUMERIC_BUNDLE = "NUMERIC_BUNDLE"
    QUALITATIVE_HIGH = "QUALITATIVE_HIGH"
    BANK_HOLIDAY = "BANK_HOLIDAY"
    SECONDARY_MACRO = "SECONDARY_MACRO"
    IGNORED = "IGNORED"


class CrossBundleStatus(str, Enum):
    """Status gabungan untuk beberapa paket berita yang rilis serentak."""

    ALIGNED = "SEARAH / TERKONFIRMASI"
    CROSS_CONFLICT = "KONFLIK LINTAS-PAKET (TUNGGU 15 MENIT)"
    SINGLE_DOMINANT = "SATU PAKET DOMINAN"
    NEUTRAL = "NETRAL (TIDAK ENTRY)"


class CalendarProviderType(str, Enum):
    """Provider kalender ekonomi yang didukung."""

    BIQUOTE = "biquote"
    FOREXFACTORY = "forexfactory"
    FINNHUB = "finnhub"
    TRADINGECONOMICS = "tradingeconomics"
    MANUAL = "manual"


class RunMode(str, Enum):
    """Mode eksekusi untuk scoring, deduplikasi, dan pencatatan jurnal."""

    MANUAL_CLI = "MANUAL_CLI"
    AUTO_POLL = "AUTO_POLL"
    SIMULATION = "SIMULATION"

    @property
    def label_id(self) -> str:
        """Label mode eksekusi dalam Bahasa Indonesia."""
        labels = {
            RunMode.MANUAL_CLI: "INPUT MANUAL CLI",
            RunMode.AUTO_POLL: "AUTO-POLL OTOMATIS",
            RunMode.SIMULATION: "SIMULASI",
        }
        return labels[self]


class MagnitudeTier(str, Enum):
    """Tingkat kekuatan kejutan data berdasarkan abs(Final_Composite)."""

    INSIGNIFICANT = "INSIGNIFICANT"
    MODERATE = "MODERATE"
    STRONG = "STRONG"
    EXTREME = "EXTREME"

    @property
    def label_id(self) -> str:
        """Label kekuatan sinyal dalam Bahasa Indonesia."""
        labels = {
            MagnitudeTier.INSIGNIFICANT: "TIDAK SIGNIFIKAN",
            MagnitudeTier.MODERATE: "SEDANG",
            MagnitudeTier.STRONG: "KUAT",
            MagnitudeTier.EXTREME: "EKSTREM",
        }
        return labels[self]


class SignalBias(str, Enum):
    """Klasifikasi arah sinyal akhir untuk XAUUSD."""

    BEARISH = "BEARISH XAUUSD VALID (BIAS SELL)"
    BULLISH = "BULLISH XAUUSD VALID (BIAS BUY)"
    CONFLICT = "KONFLIK / CAMPURAN (TUNGGU 15 MENIT)"
    NO_TRADE = "TIDAK ENTRY (DEVIASI TIDAK SIGNIFIKAN)"


class PreReleaseBias(str, Enum):
    """Arah bias gabungan dari indikator pendukung pra-rilis per pilar."""

    HAWKISH = "CONDONG HAWKISH USD (BEARISH XAU)"
    DOVISH = "CONDONG DOVISH USD (BULLISH XAU)"
    MIXED = "CAMPURAN / NETRAL"
    UNSET = "BELUM DIISI"


class ConfluenceTag(str, Enum):
    """Status keselarasan antara sinyal aktual T+0 dan bias pra-rilis."""

    HIGH_CONFLUENCE = "HIGH CONFLUENCE"
    MAXIMUM_SURPRISE = "MAXIMUM SURPRISE"
    NO_PRE_RELEASE_BIAS = "TANPA BIAS PRA-RILIS"


@dataclass(frozen=True)
class LeadingIndicatorSpec:
    """Spesifikasi satu indikator pendukung pra-rilis untuk sebuah Pilar Makro."""

    key: str
    name: str
    description: str
    external_url: Optional[str] = None
    external_label: Optional[str] = None
    auto_source: Optional[str] = None  # "schedule:adp" | "journal:PPI_BUNDLE" | "journal:CPI_BUNDLE"


@dataclass(frozen=True)
class MacroPillarSpec:
    """Definisi statis satu Pilar Makro (Tenaga Kerja, CPI/PPI, PCE, Pertumbuhan)."""

    key: str
    title: str
    short_title: str
    subtitle: str
    accent_color: str
    bundle_keys: tuple[str, ...]
    leading_indicators: tuple[LeadingIndicatorSpec, ...]


@dataclass(frozen=True)
class TriggerThresholdMap:
    """Peta ambang angka Aktual (Decimal eksak) untuk memicu BUY / SKIP / SELL."""

    bundle_key: str
    bundle_name: str
    anchor_indicator_key: str
    anchor_display_name: str
    anchor_unit: UnitType
    anchor_polarity: int
    anchor_std_dev: Decimal
    anchor_normalized_weight: Decimal
    anchor_forecast: Decimal
    market_regime: MarketRegime
    regime_rule: RegimeRule
    requested_multiplier: Decimal
    effective_multiplier: Decimal
    sell_operator: str  # ">=" (polaritas +1) atau "<=" (polaritas -1)
    buy_operator: str  # "<=" (polaritas +1) atau ">=" (polaritas -1)
    sell_trigger_actual: Decimal
    buy_trigger_actual: Decimal
    strong_sell_trigger_actual: Decimal
    strong_buy_trigger_actual: Decimal
    sell_delta: Decimal
    buy_delta: Decimal
    is_multi_component: bool
    footnote: Optional[str] = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConfluenceEvaluation:
    """Hasil perbandingan sinyal aktual T+0 terhadap bias pra-rilis pilar aktif."""

    tag: ConfluenceTag
    pre_release_bias: PreReleaseBias
    message: str
    journal_prefix: str


@dataclass(frozen=True)
class RegimeRule:
    """Ambang batas Hawkish/Dovish asimetris dan catatan trading per regime."""

    regime: MarketRegime
    bearish_threshold: Decimal
    bullish_threshold: Decimal
    note: str


@dataclass(frozen=True)
class IndicatorSpec:
    """Spesifikasi kuantitatif statis untuk satu indikator ekonomi AS."""

    key: str
    display_name: str
    category: str
    canonical_unit: UnitType
    historical_std_dev: Decimal
    polarity: int  # +1 = lebih tinggi -> Hawkish USD / Bearish XAUUSD; -1 = kebalikan
    plausible_min: Decimal
    plausible_max: Decimal
    ff_title_patterns: tuple[str, ...]
    exclude_substrings: tuple[str, ...] = ()
    placeholder: str = "mis. 0,3%"


@dataclass(frozen=True)
class ReleaseBundleSpec:
    """Definisi statis untuk satu paket rilis ekonomi yang keluar bersamaan."""

    key: str
    display_name: str
    weights: dict[str, Decimal]
    primary_revision_indicator: str
    is_single_release: bool = False
    revision_weight: Decimal = Decimal("0.15")
    revision_contribution_cap: Decimal = Decimal("0.75")
    revision_hard_conflict_z: Optional[Decimal] = None


@dataclass(frozen=True)
class ParsedValue:
    """Nilai numerik tervalidasi hasil parsing aman lintas-lokal."""

    value: Decimal
    unit: UnitType
    raw_input: str
    normalization_note: Optional[str] = None


@dataclass(frozen=True)
class PlausibilityResult:
    """Hasil pemeriksaan apakah nilai berada dalam batas wajar indikator."""

    is_plausible: bool
    value: Decimal
    min_bound: Decimal
    max_bound: Decimal
    message: Optional[str] = None


@dataclass(frozen=True)
class IndicatorReading:
    """Input numerik mentah untuk satu indikator dalam evaluasi rilis."""

    indicator_key: str
    actual: Optional[Decimal] = None
    forecast: Optional[Decimal] = None
    old_previous: Optional[Decimal] = None
    revised_previous: Optional[Decimal] = None
    normalization_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScoredComponent:
    """Hasil perhitungan kuantitatif untuk satu indikator dalam paket."""

    indicator_key: str
    display_name: str
    unit: UnitType
    polarity: int
    historical_std_dev: Decimal
    actual: Optional[Decimal]
    forecast: Optional[Decimal]
    old_previous: Optional[Decimal]
    revised_previous: Optional[Decimal]
    raw_weight: Decimal
    normalized_weight: Decimal
    unclipped_z_score: Optional[Decimal]
    z_score: Optional[Decimal]
    was_capped: bool
    is_active: bool


@dataclass(frozen=True)
class ScoringResult:
    """Output kuantitatif lengkap dari mesin penilaian berita."""

    bundle_key: str
    bundle_name: str
    run_mode: RunMode
    market_regime: MarketRegime
    regime_rule: RegimeRule
    macro_multiplier: Decimal
    timestamp_utc: datetime
    timestamp_et: str
    timestamp_wib: str
    components: tuple[ScoredComponent, ...]
    revision_indicator: Optional[str]
    revision_z_score: Optional[Decimal]
    revision_was_capped: bool
    primary_composite: Decimal
    revision_contribution: Decimal
    raw_composite: Decimal
    final_composite: Decimal
    magnitude: MagnitudeTier
    signal_bias: SignalBias
    has_hard_conflict: bool
    conflict_reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    normalization_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class CrossBundleEvaluation:
    """Hasil evaluasi gabungan ketika 2+ paket resmi rilis serentak."""

    results: tuple[ScoringResult, ...]
    has_cross_conflict: bool
    status: CrossBundleStatus
    conflict_summary: Optional[str] = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class CalendarEvent:
    """Event kalender yang telah dinormalisasi dari provider eksternal."""

    event_id: str
    title: str
    country: str
    impact: str
    timestamp_utc: datetime
    timestamp_et: str
    timestamp_wib: str
    forecast_raw: str
    previous_raw: str
    actual_raw: str
    forecast: Optional[Decimal]
    previous: Optional[Decimal]
    actual: Optional[Decimal]
    indicator_key: Optional[str]
    bundle_key: Optional[str]
    provider: str
    revised_previous: Optional[Decimal] = None
    category: EventCategory = EventCategory.SECONDARY_MACRO
    xau_impact_label: str = "SEDANG"
    enriched_from: Optional[str] = None


@dataclass(frozen=True)
class EventGroup:
    """Kelompok event USD dengan waktu rilis yang persis sama."""

    timestamp_utc: datetime
    timestamp_et: str
    timestamp_wib: str
    events: tuple[CalendarEvent, ...]
    distinct_bundles: tuple[str, ...]
    is_concurrent_high_impact: bool
    concurrency_warning: Optional[str] = None


@dataclass(frozen=True)
class ScheduleFetchResult:
    """Payload hasil pengambilan jadwal dari BaseCalendarProvider."""

    provider: str
    events: tuple[CalendarEvent, ...]
    groups: tuple[EventGroup, ...]
    from_cache: bool
    is_stale_cache: bool
    fetched_at_utc: Optional[datetime]
    warnings: tuple[str, ...] = ()
    bank_holidays: tuple[CalendarEvent, ...] = ()
    suggest_thin_liquidity: bool = False
    thin_liquidity_alert: Optional[str] = None
    detected_holidays: tuple[CalendarEvent, ...] = ()

    @property
    def thin_liquidity_detected(self) -> bool:
        """Alias eksplisit untuk status deteksi likuiditas tipis."""
        return self.suggest_thin_liquidity


@dataclass(frozen=True)
class NonUsdCurrencySpec:
    """Metadata pemetaan volatilitas mata uang Non-USD (read-only radar)."""

    currency: str
    affected_pairs: tuple[str, ...]
    xauusd_indirect_effect: str


@dataclass(frozen=True)
class NonUsdRadarEvent:
    """Satu event berita Non-USD pada Radar Volatilitas Harian (tanpa Z-Score)."""

    event_id: str
    currency: str
    title: str
    impact: str
    impact_label_id: str
    timestamp_utc: datetime
    timestamp_et: str
    timestamp_wib: str
    forecast_raw: str
    previous_raw: str
    actual_raw: str
    affected_pairs: tuple[str, ...]
    xauusd_indirect_effect: str
    provider: str


@dataclass(frozen=True)
class NonUsdRadarResult:
    """Hasil pengambilan Radar Berita Non-USD dari feed ForexFactory."""

    provider: str
    events: tuple[NonUsdRadarEvent, ...]
    from_cache: bool
    is_stale_cache: bool
    fetched_at_utc: Optional[datetime]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class TelegramDispatchResult:
    """Status hasil pengiriman notifikasi Telegram."""

    sent: bool
    dry_run: bool
    status_code: Optional[int]
    attempts: int
    message_preview: str
    error: Optional[str] = None


@dataclass(frozen=True)
class JournalWriteResult:
    """Status hasil penulisan satu baris ke jurnal evaluasi CSV."""

    written: bool
    path: Path
    reason: str


@dataclass(frozen=True)
class AppSettings:
    """Konfigurasi runtime tervalidasi dari file .env dan environment sistem."""

    base_dir: Path
    cache_dir: Path
    state_dir: Path
    logs_dir: Path
    journal_path: Path
    processed_events_path: Path
    ff_cache_path: Path
    biquote_cache_path: Path
    telegram_bot_token: str
    telegram_chat_id: str
    telegram_enabled: bool
    calendar_provider: CalendarProviderType
    finnhub_api_key: str
    tradingeconomics_api_key: str
    macro_multiplier: Decimal
    market_regime: MarketRegime
    app_access_pin: str = ""
    cron_secret: str = ""
    web_app_url: str = "https://news-analys.vercel.app"
    is_vercel: bool = False
    config_warnings: tuple[str, ...] = field(default_factory=tuple)

    def secret_values(self) -> tuple[str, ...]:
        """Kembalikan seluruh token/API key non-kosong untuk sensor keamanan."""
        candidates = (
            self.telegram_bot_token,
            self.finnhub_api_key,
            self.tradingeconomics_api_key,
            self.app_access_pin,
            self.cron_secret,
        )
        return tuple(secret for secret in candidates if secret and len(secret.strip()) >= 4)
