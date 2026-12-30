"""Adapter provider kalender ekonomi, filter relevansi XAUUSD, cross-enrichment, & auto-polling."""

from __future__ import annotations

import re
import time
from abc import ABC, abstractmethod
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import requests

from config import (
    BANK_HOLIDAY_KEYWORDS,
    BIQUOTE_CACHE_TTL_SECONDS,
    BIQUOTE_CALENDAR_URL,
    DYNAMIC_BYPASS_MIN_COOLDOWN_SECONDS,
    DYNAMIC_BYPASS_POST_RELEASE_SECONDS,
    DYNAMIC_BYPASS_PRE_RELEASE_SECONDS,
    FF_CACHE_TTL_SECONDS,
    FF_CALENDAR_URL,
    GLOBAL_HOLIDAY_KEYWORDS,
    IGNORED_NON_XAU_KEYWORDS,
    INDICATOR_TO_BUNDLE,
    INDICATORS,
    LEADING_ADP_DIFF_THRESHOLD,
    LEADING_CLAIMS_DIFF_THRESHOLD,
    LEADING_JOLTS_DIFF_THRESHOLD,
    LEADING_PMI_NEUTRAL_LEVEL,
    LIVE_MIN_REFRESH_INTERVAL_SECONDS,
    MAJOR_HOLIDAY_CURRENCIES,
    NON_USD_RADAR_CURRENCIES,
    QUALITATIVE_XAU_KEYWORDS,
    RELEASE_BUNDLES,
    SECONDARY_REGIONAL_PMI_KEYWORDS,
)
from models import (
    AppSettings,
    CalendarEvent,
    CalendarProviderType,
    EventCategory,
    EventGroup,
    IndicatorReading,
    NonUsdRadarEvent,
    NonUsdRadarResult,
    ReleaseBundleSpec,
    ScheduleFetchResult,
    UnitType,
)
from utils import (
    atomic_write_json,
    format_et,
    format_wib,
    now_utc,
    parse_economic_value,
    parse_iso_timestamp,
    safe_read_json,
    sanitize_secrets,
    to_et,
    to_wib,
)

USER_AGENT: str = "XAUUSD-News-Analyzer/1.0 (Quantitative Economic Calendar Client)"
PROVIDER_TIMEOUT: tuple[float, float] = (5.0, 10.0)
POLL_HTTP_TIMEOUT: tuple[float, float] = (3.0, 5.0)
ENRICH_MATCH_TOLERANCE_SECONDS: int = 5 * 60  # Toleransi pencocokan +/- 5 menit
BANK_HOLIDAY_TIME_LABEL: str = "Sepanjang Hari (All Day)"

_WHITESPACE_RE = re.compile(r"\s+")

# Cache in-memory level modul sebagai cadangan/pendamping saat filesystem serverless read-only
_MEMORY_CACHE: dict[str, tuple[datetime, list[dict[str, Any]]]] = {}
# Penjaga rate-limit global untuk polling live (in-memory + /tmp state)
_LAST_LIVE_REFRESH_UTC: dict[str, datetime] = {}


def clear_memory_cache() -> None:
    """Bersihkan cache in-memory & penjaga rate-limit live (berguna untuk pengujian unit)."""
    _MEMORY_CACHE.clear()
    _LAST_LIVE_REFRESH_UTC.clear()


class ProviderFallbackError(RuntimeError):
    """Dilempar oleh provider polling saat 401/403/429/timeout agar beralih ke Mode Manual."""

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ProcessedEventStore:
    """Penyimpanan idempotensi persisten khusus untuk mode AUTO_POLL."""

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path.resolve()

    @staticmethod
    def make_event_key(bundle_key: str, release_ts_utc: datetime) -> str:
        """Bangun kunci deterministik kanonis untuk satu jadwal rilis paket."""
        ts_str = release_ts_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        return f"{bundle_key.strip().upper()}@{ts_str}"

    def _load(self) -> dict[str, dict[str, str]]:
        raw = safe_read_json(self.state_path, default={})
        if isinstance(raw, dict):
            return raw
        return {}

    def is_processed(self, event_key: str) -> bool:
        """Kembalikan True jika event_key sudah pernah diproses di mode AUTO_POLL."""
        records = self._load()
        return event_key in records

    def mark_processed(
        self,
        event_key: str,
        *,
        bundle_key: str,
        provider: str,
        dry_run: bool = False,
    ) -> bool:
        """Simpan event_key ke state/processed_events.json kecuali saat dry_run=True."""
        if dry_run:
            return False
        records = self._load()
        records[event_key] = {
            "bundle_key": bundle_key,
            "provider": provider,
            "processed_at_utc": now_utc().isoformat(),
        }
        atomic_write_json(self.state_path, records)
        return True


def _normalize_title(title: str) -> str:
    """Ubah ke huruf kecil dan rapikan spasi ganda untuk pencocokan judul akurat."""
    return _WHITESPACE_RE.sub(" ", title.strip().lower())


def _normalize_country_currency(raw_country: str, raw_currency: str = "") -> str:
    """Normalisasi kode negara/mata uang ke kode mata uang 3 huruf (USD/EUR/GBP/JPY)."""
    cc = raw_currency.strip().upper()
    if cc in MAJOR_HOLIDAY_CURRENCIES:
        return cc
    c = raw_country.strip().upper()
    mapping = {
        "US": "USD",
        "USA": "USD",
        "USD": "USD",
        "EU": "EUR",
        "EZ": "EUR",
        "EMU": "EUR",
        "EUR": "EUR",
        "DE": "EUR",
        "FR": "EUR",
        "GB": "GBP",
        "UK": "GBP",
        "GBP": "GBP",
        "JP": "JPY",
        "JPN": "JPY",
        "JPY": "JPY",
    }
    return mapping.get(c, cc or c)


def map_event_title_to_indicator(title: str) -> Optional[str]:
    """Petakan judul kalender eksternal ke kunci INDICATORS secara aman.

    Mengecek kecocokan persis terlebih dahulu, lalu kecocokan substring terpanjang
    sambil mematuhi exclude_substrings (mencegah 'Core CPI' salah masuk ke 'CPI').
    """
    normalized = _normalize_title(title)
    if not normalized:
        return None

    # Tahap 1: kecocokan persis
    for ind_key, spec in INDICATORS.items():
        if any(excl in normalized for excl in spec.exclude_substrings):
            continue
        if normalized in spec.ff_title_patterns:
            return ind_key

    # Tahap 2: kecocokan substring pola terpanjang (paling spesifik terlebih dahulu)
    candidates: list[tuple[int, str, str]] = []
    for ind_key, spec in INDICATORS.items():
        if any(excl in normalized for excl in spec.exclude_substrings):
            continue
        for pattern in spec.ff_title_patterns:
            if pattern in normalized:
                candidates.append((len(pattern), ind_key, pattern))

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def classify_xau_event(
    title: str,
    currency: str,
    raw_impact: str,
    indicator_key: Optional[str],
    *,
    event_type: str = "",
) -> tuple[EventCategory, str, Optional[str]]:
    """Klasifikasikan relevansi event terhadap XAUUSD tanpa mengandalkan label mentah provider.

    Mengembalikan (EventCategory, label_dampak_xau, bundle_key_override).
    """
    low_title = _normalize_title(title)
    low_impact = raw_impact.strip().lower()
    low_type = event_type.strip().lower()
    curr = currency.strip().upper()

    # 1. Bank Holiday pada mata uang utama (USD/EUR/GBP/JPY)
    if curr in MAJOR_HOLIDAY_CURRENCIES and (
        low_impact == "holiday"
        or low_type == "holiday"
        or any(kw in low_title for kw in BANK_HOLIDAY_KEYWORDS)
    ):
        return EventCategory.BANK_HOLIDAY, "LIBUR BANK", "BANK_HOLIDAY"

    # 2. Event Kualitatif XAUUSD (FOMC, Fed Chair Powell, Federal Funds Rate, dll.)
    if curr == "USD" and any(kw in low_title for kw in QUALITATIVE_XAU_KEYWORDS):
        return EventCategory.QUALITATIVE_HIGH, "TINGGI (KUALITATIF)", "FOMC_FED"

    # 3. Whitelist Numerik Tier 1 (hanya indikator pada 9 paket resmi XAUUSD)
    if curr == "USD" and indicator_key is not None and indicator_key in INDICATOR_TO_BUNDLE:
        bundle_key = INDICATOR_TO_BUNDLE[indicator_key]
        if bundle_key in RELEASE_BUNDLES:
            return EventCategory.NUMERIC_BUNDLE, "TINGGI", bundle_key

    # 4. Blacklist kebisingan energi / non-XAUUSD
    if any(kw in low_title for kw in IGNORED_NON_XAU_KEYWORDS):
        return EventCategory.IGNORED, "RENDAH", None

    # 5. Downgrade PMI regional (Chicago, Empire State, Philly Fed, dll.) & makro sekunder
    if any(kw in low_title for kw in SECONDARY_REGIONAL_PMI_KEYWORDS):
        return EventCategory.SECONDARY_MACRO, "SEDANG", None

    return EventCategory.SECONDARY_MACRO, "SEDANG", None


def _safe_parse_optional_field(raw_val: Any, indicator_key: Optional[str]) -> Optional[Decimal]:
    """Parse field provider menjadi Decimal jika indicator_key dikenal; tidak pernah crash."""
    if raw_val is None or indicator_key is None or indicator_key not in INDICATORS:
        return None
    spec = INDICATORS[indicator_key]
    try:
        parsed = parse_economic_value(raw_val, spec.canonical_unit)
        return parsed.value if parsed is not None else None
    except ValueError:
        return None


def get_holiday_calendar_date(evt: CalendarEvent) -> date:
    """Ambil tanggal kalender kanonis Bank Holiday tanpa pergeseran tengah malam UTC Biquote."""
    if (
        evt.provider.strip().lower().startswith("biquote")
        and evt.timestamp_utc.hour == 0
        and evt.timestamp_utc.minute == 0
    ):
        return evt.timestamp_utc.date()
    return to_et(evt.timestamp_utc).date()


def find_thin_liquidity_holidays(
    bank_holidays: Sequence[CalendarEvent],
    *,
    reference_utc: Optional[datetime] = None,
) -> tuple[bool, Optional[str], tuple[CalendarEvent, ...]]:
    """Deteksi THIN_LIQUIDITY (48 jam) dari Bank Holiday USD/Global (H..H+2) atau >=2 mayor (H/H+1)."""
    if not bank_holidays:
        return False, None, ()

    ref_time = reference_utc if reference_utc is not None else now_utc()
    today_et = to_et(ref_time).date()
    today_wib = to_wib(ref_time).date()
    window_48h_dates = {
        today_et,
        today_et + timedelta(days=1),
        today_et + timedelta(days=2),
        today_wib,
        today_wib + timedelta(days=1),
        today_wib + timedelta(days=2),
    }
    window_24h_dates = {
        today_et,
        today_et + timedelta(days=1),
        today_wib,
        today_wib + timedelta(days=1),
    }

    matched_by_key: dict[tuple[str, str], CalendarEvent] = {}
    window_24h_currencies: set[str] = set()
    usd_or_global_hit = False

    for evt in bank_holidays:
        if evt.category != EventCategory.BANK_HOLIDAY:
            continue
        curr = evt.country.strip().upper()
        evt_date = get_holiday_calendar_date(evt)
        low_title = _normalize_title(evt.title)
        is_global_kw = any(kw in low_title for kw in GLOBAL_HOLIDAY_KEYWORDS)
        is_usd_or_global = (curr == "USD") or is_global_kw

        in_48h = evt_date in window_48h_dates
        in_24h = evt_date in window_24h_dates
        if not in_48h:
            continue
        if curr not in MAJOR_HOLIDAY_CURRENCIES and not is_global_kw:
            continue

        dedup_key = (curr, evt_date.isoformat())
        normalized_evt = replace(
            evt,
            timestamp_et=BANK_HOLIDAY_TIME_LABEL,
            timestamp_wib=BANK_HOLIDAY_TIME_LABEL,
        )

        if is_usd_or_global and in_48h:
            usd_or_global_hit = True
            if dedup_key not in matched_by_key:
                matched_by_key[dedup_key] = normalized_evt
        elif in_24h and curr in MAJOR_HOLIDAY_CURRENCIES:
            window_24h_currencies.add(curr)
            if dedup_key not in matched_by_key:
                matched_by_key[dedup_key] = normalized_evt

    major_24h_count = len(window_24h_currencies & MAJOR_HOLIDAY_CURRENCIES)
    should_suggest = usd_or_global_hit or (major_24h_count >= 2)
    if not should_suggest:
        return False, None, ()

    detected = tuple(
        sorted(
            matched_by_key.values(),
            key=lambda e: (get_holiday_calendar_date(e), e.country, e.title),
        )
    )
    details = sorted(
        {
            f"{evt.country} ({get_holiday_calendar_date(evt).isoformat()}: {evt.title} — {BANK_HOLIDAY_TIME_LABEL})"
            for evt in detected
        }
    )
    alert = (
        "PERINGATAN LIKUIDITAS TIPIS (LIBUR BANK 48 JAM H / H+1 / H+2): Terdeteksi libur bank pada "
        f"{', '.join(details)}. Spread rawan melebar & rawan whipsaw — disarankan "
        "menggunakan regime THIN_LIQUIDITY (batas +/-0.90)."
    )
    return True, alert, detected


def detect_thin_liquidity_from_holidays(
    bank_holidays: Sequence[CalendarEvent],
    *,
    reference_utc: Optional[datetime] = None,
) -> tuple[bool, Optional[str]]:
    """Wrapper kompatibilitas 2-tuple untuk deteksi THIN_LIQUIDITY (48 jam)."""
    suggest, alert, _ = find_thin_liquidity_holidays(
        bank_holidays,
        reference_utc=reference_utc,
    )
    return suggest, alert


def group_events_by_timestamp(events: Sequence[CalendarEvent]) -> tuple[EventGroup, ...]:
    """Kelompokkan event USD yang rilis di waktu persis sama dan tandai rilis serentak XAUUSD."""
    grouped: dict[datetime, list[CalendarEvent]] = defaultdict(list)
    for event in events:
        grouped[event.timestamp_utc].append(event)

    result_groups: list[EventGroup] = []
    for ts_utc in sorted(grouped.keys()):
        slot_events = tuple(grouped[ts_utc])
        distinct_bundles: list[str] = []
        qualitative_titles: list[str] = []

        for evt in slot_events:
            if evt.category == EventCategory.NUMERIC_BUNDLE and evt.bundle_key is not None:
                if evt.bundle_key not in distinct_bundles:
                    distinct_bundles.append(evt.bundle_key)
            elif evt.category == EventCategory.QUALITATIVE_HIGH:
                qualitative_titles.append(evt.title)

        total_tier1_sources = len(distinct_bundles) + len(qualitative_titles)
        is_concurrent = total_tier1_sources > 1
        concurrency_warning: Optional[str] = None
        if is_concurrent:
            labels = list(distinct_bundles) + [f"Kualitatif: {t}" for t in qualitative_titles]
            concurrency_warning = (
                "BERITA BERDAMPAK TINGGI SERENTAK (CONCURRENT HIGH-IMPACT EVENTS) pada "
                f"{format_wib(ts_utc)} / {format_et(ts_utc)}: {', '.join(labels)}"
            )

        result_groups.append(
            EventGroup(
                timestamp_utc=ts_utc,
                timestamp_et=format_et(ts_utc),
                timestamp_wib=format_wib(ts_utc),
                events=slot_events,
                distinct_bundles=tuple(distinct_bundles),
                is_concurrent_high_impact=is_concurrent,
                concurrency_warning=concurrency_warning,
            )
        )

    return tuple(result_groups)


def should_bypass_schedule_cache(
    cached_events: Sequence[CalendarEvent],
    cached_at_utc: Optional[datetime],
    *,
    current_utc: Optional[datetime] = None,
    pre_release_seconds: int = DYNAMIC_BYPASS_PRE_RELEASE_SECONDS,
    post_release_seconds: int = DYNAMIC_BYPASS_POST_RELEASE_SECONDS,
    min_cooldown_seconds: int = DYNAMIC_BYPASS_MIN_COOLDOWN_SECONDS,
) -> bool:
    """True bila ada event Tier 1 dalam T-30m s/d T+5m DAN lolos cooldown anti-429."""
    if cached_at_utc is None or not cached_events:
        return False
    now_dt = current_utc if current_utc is not None else now_utc()
    age_s = (now_dt - cached_at_utc).total_seconds()
    if age_s < min_cooldown_seconds:
        return False

    for evt in cached_events:
        if evt.category not in (EventCategory.NUMERIC_BUNDLE, EventCategory.QUALITATIVE_HIGH):
            continue
        time_to_release_s = (evt.timestamp_utc - now_dt).total_seconds()
        if -post_release_seconds <= time_to_release_s <= pre_release_seconds:
            return True
    return False


def _events_match_for_enrichment(evt_a: CalendarEvent, evt_b: CalendarEvent) -> bool:
    """Cek apakah dua event dari Biquote & ForexFactory merujuk rilis yang sama (+/-5m)."""
    if evt_a.country != evt_b.country:
        return False
    if abs((evt_a.timestamp_utc - evt_b.timestamp_utc).total_seconds()) > ENRICH_MATCH_TOLERANCE_SECONDS:
        return False
    if evt_a.indicator_key is not None and evt_a.indicator_key == evt_b.indicator_key:
        return True
    norm_a = _normalize_title(evt_a.title)
    norm_b = _normalize_title(evt_b.title)
    if norm_a == norm_b:
        return True
    if evt_a.category == EventCategory.QUALITATIVE_HIGH and evt_b.category == EventCategory.QUALITATIVE_HIGH:
        # Cocokkan FOMC / Powell pada slot waktu yang sama
        for kw in QUALITATIVE_XAU_KEYWORDS:
            if kw in norm_a and kw in norm_b:
                return True
    return False


def enrich_schedule_with_forexfactory(
    primary: ScheduleFetchResult,
    ff_schedule: ScheduleFetchResult,
    *,
    reference_utc: Optional[datetime] = None,
) -> ScheduleFetchResult:
    """Gabungkan & lengkapi jadwal Biquote dengan ForexFactory tanpa menimpa data valid.

    1. Backfill forecast/previous/actual yang None pada primary dari ForexFactory (+/-5m).
    2. Tambahkan event QUALITATIVE_HIGH (FOMC/Powell) & NUMERIC_BUNDLE dari FF bila belum ada.
    3. Gabungkan daftar Bank Holiday utama (USD/EUR/GBP/JPY) & evaluasi THIN_LIQUIDITY.
    """
    merged_events: list[CalendarEvent] = []
    matched_ff_ids: set[str] = set()

    for p_evt in primary.events:
        best_ff: Optional[CalendarEvent] = None
        for ff_evt in ff_schedule.events:
            if _events_match_for_enrichment(p_evt, ff_evt):
                best_ff = ff_evt
                matched_ff_ids.add(ff_evt.event_id)
                break

        if best_ff is None:
            merged_events.append(p_evt)
            continue

        # Backfill HANYA field yang masih None/kosong — jangan pernah menimpa nilai valid primary!
        new_fcst = p_evt.forecast if p_evt.forecast is not None else best_ff.forecast
        new_fcst_raw = p_evt.forecast_raw if p_evt.forecast is not None or p_evt.forecast_raw else best_ff.forecast_raw
        new_prev = p_evt.previous if p_evt.previous is not None else best_ff.previous
        new_prev_raw = p_evt.previous_raw if p_evt.previous is not None or p_evt.previous_raw else best_ff.previous_raw
        new_act = p_evt.actual if p_evt.actual is not None else best_ff.actual
        new_act_raw = p_evt.actual_raw if p_evt.actual is not None or p_evt.actual_raw else best_ff.actual_raw

        was_enriched = (
            (p_evt.forecast is None and new_fcst is not None)
            or (p_evt.previous is None and new_prev is not None)
            or (p_evt.actual is None and new_act is not None)
            or (not p_evt.forecast_raw and bool(new_fcst_raw))
            or (not p_evt.previous_raw and bool(new_prev_raw))
        )

        merged_events.append(
            replace(
                p_evt,
                forecast=new_fcst,
                forecast_raw=new_fcst_raw,
                previous=new_prev,
                previous_raw=new_prev_raw,
                actual=new_act,
                actual_raw=new_act_raw,
                enriched_from=ff_schedule.provider if was_enriched else p_evt.enriched_from,
            )
        )

    # Tambahkan event QUALITATIVE_HIGH, USD BANK_HOLIDAY, & NUMERIC_BUNDLE dari FF yg belum ada
    for ff_evt in ff_schedule.events:
        if ff_evt.event_id in matched_ff_ids:
            continue
        if ff_evt.category in (
            EventCategory.QUALITATIVE_HIGH,
            EventCategory.BANK_HOLIDAY,
            EventCategory.NUMERIC_BUNDLE,
        ):
            # Pastikan tidak duplikat pada hari/slot yang sama
            already_exists = any(
                _events_match_for_enrichment(existing, ff_evt)
                or (
                    existing.category == EventCategory.BANK_HOLIDAY
                    and ff_evt.category == EventCategory.BANK_HOLIDAY
                    and existing.country == ff_evt.country
                    and (
                        get_holiday_calendar_date(existing) == get_holiday_calendar_date(ff_evt)
                        or abs((existing.timestamp_utc - ff_evt.timestamp_utc).total_seconds()) <= 18 * 3600
                    )
                )
                for existing in merged_events
            )
            if not already_exists:
                merged_events.append(replace(ff_evt, enriched_from=ff_schedule.provider))

    merged_events.sort(key=lambda evt: (evt.timestamp_utc, evt.title))

    # Gabungkan seluruh Bank Holiday mata uang utama (USD/EUR/GBP/JPY) tanpa duplikat (curr, date)
    holiday_map: dict[tuple[str, str], CalendarEvent] = {}
    for h_evt in (*primary.bank_holidays, *ff_schedule.bank_holidays):
        key = (h_evt.country.upper(), get_holiday_calendar_date(h_evt).isoformat())
        if key not in holiday_map:
            holiday_map[key] = h_evt
    merged_holidays = tuple(
        sorted(
            holiday_map.values(),
            key=lambda evt: (get_holiday_calendar_date(evt), evt.country, evt.title),
        )
    )

    suggest_thin, thin_alert, detected_hols = find_thin_liquidity_holidays(
        merged_holidays,
        reference_utc=reference_utc,
    )

    combined_warnings = list(primary.warnings)
    for w in ff_schedule.warnings:
        if w not in combined_warnings:
            combined_warnings.append(w)

    provider_label = (
        f"{primary.provider}+{ff_schedule.provider}"
        if (ff_schedule.events or ff_schedule.bank_holidays) and primary.provider != ff_schedule.provider
        else primary.provider
    )

    return ScheduleFetchResult(
        provider=provider_label,
        events=tuple(merged_events),
        groups=group_events_by_timestamp(merged_events),
        from_cache=primary.from_cache,
        is_stale_cache=primary.is_stale_cache,
        fetched_at_utc=primary.fetched_at_utc,
        warnings=tuple(combined_warnings),
        bank_holidays=merged_holidays,
        suggest_thin_liquidity=suggest_thin,
        thin_liquidity_alert=thin_alert,
        detected_holidays=detected_hols,
    )


class BaseCalendarProvider(ABC):
    """Antarmuka adapter abstrak untuk semua provider kalender ekonomi."""

    provider_name: str

    @abstractmethod
    def fetch_schedule(self, *, force_refresh: bool = False) -> ScheduleFetchResult:
        """Ambil jadwal kalender ekonomi USD berdampak tinggi / terpantau."""

    def fetch_live_actuals(
        self,
        bundle: ReleaseBundleSpec,
        target_ts_utc: datetime,
    ) -> dict[str, IndicatorReading]:
        """Ambil data aktual live untuk auto-polling."""
        raise ProviderFallbackError(
            f"Provider '{self.provider_name}' tidak mendukung auto-polling live; "
            f"beralih ke Mode Input Manual Cepat."
        )


class BiquoteProvider(BaseCalendarProvider):
    """Provider kalender ekonomi AS gratis tanpa API key (aktual, forecast, dan revisi)."""

    provider_name = "biquote"

    def __init__(
        self,
        cache_path: Path,
        *,
        ttl_seconds: int = BIQUOTE_CACHE_TTL_SECONDS,
        calendar_url: str = BIQUOTE_CALENDAR_URL,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.cache_path = cache_path.resolve()
        self.ttl_seconds = ttl_seconds
        self.calendar_url = calendar_url
        self._session = session if session is not None else requests.Session()

    def _read_cache(self) -> tuple[Optional[datetime], Optional[list[dict[str, Any]]]]:
        data = safe_read_json(self.cache_path, default=None)
        if isinstance(data, dict) and isinstance(data.get("events"), list):
            fetched_raw = data.get("fetched_at_utc")
            fetched_dt: Optional[datetime] = None
            if isinstance(fetched_raw, str):
                try:
                    fetched_dt = parse_iso_timestamp(fetched_raw)
                except ValueError:
                    fetched_dt = None
            return fetched_dt, data["events"]
        mem_hit = _MEMORY_CACHE.get(str(self.cache_path))
        if mem_hit is not None:
            return mem_hit[0], mem_hit[1]
        return None, None

    def _write_cache(self, raw_events: list[dict[str, Any]], fetched_at: datetime) -> None:
        _MEMORY_CACHE[str(self.cache_path)] = (fetched_at, raw_events)
        try:
            atomic_write_json(
                self.cache_path,
                {"fetched_at_utc": fetched_at.isoformat(), "events": raw_events},
            )
        except OSError:
            # Tetap berjalan mulus memakai in-memory cache jika filesystem read-only
            return

    @staticmethod
    def _parse_biquote_number(
        raw_val: Any,
        indicator_key: Optional[str],
        multiplier: str,
    ) -> Optional[Decimal]:
        """Parse angka Biquote sesuai multiplier satuan dan aman terhadap 0.0 / NaN."""
        if raw_val is None or indicator_key is None or indicator_key not in INDICATORS:
            return None
        spec = INDICATORS[indicator_key]
        mult_clean = multiplier.strip().lower()
        if isinstance(raw_val, (int, float, Decimal)) and not isinstance(raw_val, bool):
            raw_dec = raw_val if isinstance(raw_val, Decimal) else Decimal(str(raw_val))
            if raw_dec.is_nan() or raw_dec.is_infinite():
                return None
            if raw_dec == Decimal("0"):
                return Decimal("0")
            if spec.canonical_unit == UnitType.THOUSANDS:
                if mult_clean == "millions":
                    return raw_dec * Decimal("1000")
                if mult_clean == "billions":
                    return raw_dec * Decimal("1000000")
                if mult_clean in ("none", "") and abs(raw_dec) >= Decimal("10000"):
                    return raw_dec / Decimal("1000")
            return raw_dec
        return _safe_parse_optional_field(raw_val, indicator_key)

    @staticmethod
    def _format_raw_display(raw_val: Any, unit: str, multiplier: str) -> str:
        """Format field numerik Biquote agar rapi ditampilkan pada tabel jadwal."""
        if raw_val is None:
            return ""
        text = str(raw_val)
        unit_low = unit.strip().lower()
        mult_low = multiplier.strip().lower()
        if unit_low == "percent":
            return f"{text}%"
        if mult_low == "thousands":
            return f"{text}K"
        if mult_low == "millions":
            return f"{text}M"
        return text

    def _parse_rows(
        self,
        rows: list[dict[str, Any]],
    ) -> tuple[tuple[CalendarEvent, ...], tuple[CalendarEvent, ...]]:
        """Parse baris Biquote menjadi (usd_events, major_bank_holidays)."""
        parsed_events: list[CalendarEvent] = []
        bank_holidays: list[CalendarEvent] = []

        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            curr = _normalize_country_currency(
                str(row.get("countryCode", "")),
                str(row.get("currency", "")),
            )
            if curr not in MAJOR_HOLIDAY_CURRENCIES:
                continue

            title = str(row.get("name", "")).strip()
            importance = str(row.get("importance", "")).strip().capitalize() or "Unknown"
            event_type = str(row.get("type", "") or "").strip()
            indicator_key = map_event_title_to_indicator(title) if curr == "USD" else None

            category, xau_impact_label, bundle_key = classify_xau_event(
                title,
                curr,
                importance,
                indicator_key,
                event_type=event_type,
            )

            # Abaikan event non-USD selain Bank Holiday
            if curr != "USD" and category != EventCategory.BANK_HOLIDAY:
                continue

            # Untuk USD: selalu loloskan Tier 1, FOMC/Fed kualitatif, Bank Holiday;
            # untuk sekunder/ignored hanya simpan bila ditandai high oleh provider
            if curr == "USD" and category in (EventCategory.SECONDARY_MACRO, EventCategory.IGNORED):
                if importance.lower() != "high":
                    continue

            raw_time = str(row.get("time", "")).strip()
            if not raw_time:
                continue
            try:
                ts_utc = parse_iso_timestamp(raw_time)
            except ValueError:
                continue

            unit_str = str(row.get("unit") or "none")
            mult_str = str(row.get("multiplier") or "none")
            actual_raw_val = row.get("actual")
            forecast_raw_val = row.get("forecast")
            prev_raw_val = row.get("previous")
            rev_prev_raw_val = row.get("revisedPrevious")

            is_holiday = category == EventCategory.BANK_HOLIDAY
            event_id = str(row.get("id") or f"biquote:{ts_utc.strftime('%Y%m%dT%H%M')}:{idx}")
            evt = CalendarEvent(
                event_id=event_id,
                title=title,
                country=curr,
                impact=importance,
                timestamp_utc=ts_utc,
                timestamp_et=BANK_HOLIDAY_TIME_LABEL if is_holiday else format_et(ts_utc),
                timestamp_wib=BANK_HOLIDAY_TIME_LABEL if is_holiday else format_wib(ts_utc),
                forecast_raw=self._format_raw_display(forecast_raw_val, unit_str, mult_str),
                previous_raw=self._format_raw_display(prev_raw_val, unit_str, mult_str),
                actual_raw=self._format_raw_display(actual_raw_val, unit_str, mult_str),
                forecast=self._parse_biquote_number(forecast_raw_val, indicator_key, mult_str),
                previous=self._parse_biquote_number(prev_raw_val, indicator_key, mult_str),
                actual=self._parse_biquote_number(actual_raw_val, indicator_key, mult_str),
                revised_previous=self._parse_biquote_number(
                    rev_prev_raw_val, indicator_key, mult_str
                ),
                indicator_key=indicator_key,
                bundle_key=bundle_key,
                provider=self.provider_name,
                category=category,
                xau_impact_label=xau_impact_label,
            )
            if category == EventCategory.BANK_HOLIDAY:
                bank_holidays.append(evt)
                if curr == "USD":
                    parsed_events.append(evt)
            else:
                parsed_events.append(evt)

        parsed_events.sort(key=lambda evt: (evt.timestamp_utc, evt.title))
        bank_holidays.sort(key=lambda evt: (evt.timestamp_utc, evt.country))
        return tuple(parsed_events), tuple(bank_holidays)

    def _query_raw(
        self,
        from_date: str,
        to_date: str,
        *,
        timeout: tuple[float, float],
    ) -> list[dict[str, Any]]:
        try:
            response = self._session.get(
                self.calendar_url,
                params={"countries": "US", "from": from_date, "to": to_date, "limit": 500},
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise ProviderFallbackError(
                f"Gangguan jaringan/timeout Biquote: {sanitize_secrets(str(exc))}"
            ) from exc

        if response.status_code in (401, 403, 429):
            raise ProviderFallbackError(
                f"Biquote menolak/membatasi permintaan (HTTP {response.status_code}).",
                status_code=response.status_code,
            )
        if response.status_code != 200:
            raise ProviderFallbackError(
                f"Biquote mengembalikan status HTTP {response.status_code}.",
                status_code=response.status_code,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderFallbackError("Biquote mengembalikan JSON tidak valid.") from exc

        if not isinstance(payload, list):
            raise ProviderFallbackError("Format respons Biquote tidak sesuai (bukan list).")
        return payload

    def fetch_schedule(
        self,
        *,
        force_refresh: bool = False,
        reference_utc: Optional[datetime] = None,
    ) -> ScheduleFetchResult:
        """Ambil jadwal mingguan AS (cache 10m + dynamic bypass T-30m + fallback stale cache)."""
        current_utc = reference_utc if reference_utc is not None else now_utc()
        cached_at, cached_rows = self._read_cache()
        warnings_list: list[str] = []

        cached_events: tuple[CalendarEvent, ...] = ()
        cached_holidays: tuple[CalendarEvent, ...] = ()
        if cached_rows is not None:
            cached_events, cached_holidays = self._parse_rows(cached_rows)

        cache_fresh = (
            not force_refresh
            and cached_rows is not None
            and cached_at is not None
            and (current_utc - cached_at).total_seconds() < self.ttl_seconds
        )
        bypass_for_upcoming = cache_fresh and should_bypass_schedule_cache(
            cached_events,
            cached_at,
            current_utc=current_utc,
        )

        if cache_fresh and not bypass_for_upcoming:
            suggest_thin, thin_alert, detected_hols = find_thin_liquidity_holidays(
                cached_holidays, reference_utc=current_utc
            )
            return ScheduleFetchResult(
                provider=self.provider_name,
                events=cached_events,
                groups=group_events_by_timestamp(cached_events),
                from_cache=True,
                is_stale_cache=False,
                fetched_at_utc=cached_at,
                warnings=(),
                bank_holidays=cached_holidays,
                suggest_thin_liquidity=suggest_thin,
                thin_liquidity_alert=thin_alert,
                detected_holidays=detected_hols,
            )

        today = current_utc.date()
        from_str = (today - timedelta(days=1)).isoformat()
        to_str = (today + timedelta(days=7)).isoformat()
        fetch_error: Optional[str] = None
        try:
            payload = self._query_raw(from_str, to_str, timeout=PROVIDER_TIMEOUT)
            self._write_cache(payload, current_utc)
            events, holidays = self._parse_rows(payload)
            suggest_thin, thin_alert, detected_hols = find_thin_liquidity_holidays(
                holidays, reference_utc=current_utc
            )
            return ScheduleFetchResult(
                provider=self.provider_name,
                events=events,
                groups=group_events_by_timestamp(events),
                from_cache=False,
                is_stale_cache=False,
                fetched_at_utc=current_utc,
                warnings=(),
                bank_holidays=holidays,
                suggest_thin_liquidity=suggest_thin,
                thin_liquidity_alert=thin_alert,
                detected_holidays=detected_hols,
            )
        except ProviderFallbackError as exc:
            fetch_error = str(exc)

        if cached_rows is not None:
            stale_ts = format_wib(cached_at) if cached_at is not None else "waktu tidak diketahui"
            warnings_list.append(
                f"PERINGATAN: {fetch_error} Menggunakan cache lama dari {stale_ts}."
            )
            suggest_thin, thin_alert, detected_hols = find_thin_liquidity_holidays(
                cached_holidays, reference_utc=current_utc
            )
            return ScheduleFetchResult(
                provider=self.provider_name,
                events=cached_events,
                groups=group_events_by_timestamp(cached_events),
                from_cache=True,
                is_stale_cache=True,
                fetched_at_utc=cached_at,
                warnings=tuple(warnings_list),
                bank_holidays=cached_holidays,
                suggest_thin_liquidity=suggest_thin,
                thin_liquidity_alert=thin_alert,
                detected_holidays=detected_hols,
            )

        warnings_list.append(
            f"PERINGATAN: {fetch_error} Tidak ada cache jadwal; lanjutkan dengan input manual."
        )
        return ScheduleFetchResult(
            provider=self.provider_name,
            events=(),
            groups=(),
            from_cache=False,
            is_stale_cache=False,
            fetched_at_utc=None,
            warnings=tuple(warnings_list),
        )

    def fetch_live_actuals(
        self,
        bundle: ReleaseBundleSpec,
        target_ts_utc: datetime,
    ) -> dict[str, IndicatorReading]:
        """Ambil data aktual & revisedPrevious live (tanpa cache) dari Biquote."""
        from_day = (target_ts_utc.date() - timedelta(days=1)).isoformat()
        to_day = (target_ts_utc.date() + timedelta(days=1)).isoformat()
        rows = self._query_raw(from_day, to_day, timeout=POLL_HTTP_TIMEOUT)
        events, _ = self._parse_rows(rows)
        return _extract_readings_for_timestamp(events, bundle, target_ts_utc)


class ForexFactoryProvider(BaseCalendarProvider):
    """Provider jadwal mingguan gratis dengan cache disk 20 menit & fallback stale cache."""

    provider_name = "forexfactory"

    def __init__(
        self,
        cache_path: Path,
        *,
        ttl_seconds: int = FF_CACHE_TTL_SECONDS,
        calendar_url: str = FF_CALENDAR_URL,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.cache_path = cache_path.resolve()
        self.ttl_seconds = ttl_seconds
        self.calendar_url = calendar_url
        self._session = session if session is not None else requests.Session()

    def _read_cache(self) -> tuple[Optional[datetime], Optional[list[dict[str, Any]]]]:
        """Baca payload cache dari disk dengan fallback ke in-memory TTL cache."""
        data = safe_read_json(self.cache_path, default=None)
        if data is not None:
            if isinstance(data, dict) and isinstance(data.get("events"), list):
                fetched_raw = data.get("fetched_at_utc")
                fetched_dt: Optional[datetime] = None
                if isinstance(fetched_raw, str):
                    try:
                        fetched_dt = parse_iso_timestamp(fetched_raw)
                    except ValueError:
                        fetched_dt = None
                return fetched_dt, data["events"]
            if isinstance(data, list):
                return None, data
        mem_hit = _MEMORY_CACHE.get(str(self.cache_path))
        if mem_hit is not None:
            return mem_hit[0], mem_hit[1]
        return None, None

    def _write_cache(self, raw_events: list[dict[str, Any]], fetched_at: datetime) -> None:
        _MEMORY_CACHE[str(self.cache_path)] = (fetched_at, raw_events)
        envelope = {
            "fetched_at_utc": fetched_at.isoformat(),
            "events": raw_events,
        }
        try:
            atomic_write_json(self.cache_path, envelope)
        except OSError:
            return

    def fetch_raw_events(
        self,
        *,
        force_refresh: bool = False,
        reference_utc: Optional[datetime] = None,
    ) -> tuple[list[dict[str, Any]], bool, bool, Optional[datetime], tuple[str, ...]]:
        """Ambil daftar mentah ForexFactory (pakai cache 20m + in-memory + stale fallback)."""
        current_utc = reference_utc if reference_utc is not None else now_utc()
        cached_at, cached_rows = self._read_cache()
        warnings_list: list[str] = []

        if (
            not force_refresh
            and cached_rows is not None
            and cached_at is not None
            and (current_utc - cached_at).total_seconds() < self.ttl_seconds
        ):
            return cached_rows, True, False, cached_at, ()

        fetch_error: Optional[str] = None
        try:
            response = self._session.get(
                self.calendar_url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=PROVIDER_TIMEOUT,
            )
            if response.status_code == 429:
                fetch_error = "ForexFactory membatasi permintaan (HTTP 429)."
            elif response.status_code != 200:
                fetch_error = f"ForexFactory mengembalikan HTTP {response.status_code}."
            else:
                payload = response.json()
                if not isinstance(payload, list):
                    fetch_error = "ForexFactory mengembalikan format JSON tidak sesuai."
                else:
                    self._write_cache(payload, current_utc)
                    return payload, False, False, current_utc, ()
        except (requests.RequestException, ValueError) as exc:
            fetch_error = f"Gagal mengambil data ForexFactory: {sanitize_secrets(str(exc))}"

        if cached_rows is not None:
            stale_ts = format_wib(cached_at) if cached_at is not None else "waktu tidak diketahui"
            warnings_list.append(
                f"PERINGATAN: {fetch_error} Menggunakan cache lama dari {stale_ts}."
            )
            return cached_rows, True, True, cached_at, tuple(warnings_list)

        warnings_list.append(
            f"PERINGATAN: {fetch_error} Tidak ada cache jadwal tersedia."
        )
        return [], False, False, None, tuple(warnings_list)

    def _parse_ff_events(
        self,
        raw_events: list[dict[str, Any]],
    ) -> tuple[tuple[CalendarEvent, ...], tuple[CalendarEvent, ...]]:
        """Normalisasi baris JSON ForexFactory menjadi (usd_events, major_bank_holidays)."""
        parsed_events: list[CalendarEvent] = []
        bank_holidays: list[CalendarEvent] = []

        for idx, row in enumerate(raw_events):
            if not isinstance(row, dict):
                continue
            curr = _normalize_country_currency(str(row.get("country", "")))
            if curr not in MAJOR_HOLIDAY_CURRENCIES:
                continue

            title = str(row.get("title", "")).strip()
            impact = str(row.get("impact", "")).strip()
            indicator_key = map_event_title_to_indicator(title) if curr == "USD" else None

            category, xau_impact_label, bundle_key = classify_xau_event(
                title,
                curr,
                impact,
                indicator_key,
            )

            if curr != "USD" and category != EventCategory.BANK_HOLIDAY:
                continue

            if curr == "USD" and category in (EventCategory.SECONDARY_MACRO, EventCategory.IGNORED):
                if impact.lower() != "high":
                    continue

            raw_date = str(row.get("date", "")).strip()
            if not raw_date:
                continue
            try:
                ts_utc = parse_iso_timestamp(raw_date)
            except ValueError:
                continue

            forecast_raw = str(row.get("forecast", "") or "").strip()
            previous_raw = str(row.get("previous", "") or "").strip()
            actual_raw = str(row.get("actual", "") or "").strip()

            is_holiday = category == EventCategory.BANK_HOLIDAY
            event_id = f"ff:{ts_utc.strftime('%Y%m%dT%H%M')}:{idx}:{curr}:{_normalize_title(title)}"
            evt = CalendarEvent(
                event_id=event_id,
                title=title,
                country=curr,
                impact=impact or "Unknown",
                timestamp_utc=ts_utc,
                timestamp_et=BANK_HOLIDAY_TIME_LABEL if is_holiday else format_et(ts_utc),
                timestamp_wib=BANK_HOLIDAY_TIME_LABEL if is_holiday else format_wib(ts_utc),
                forecast_raw=forecast_raw,
                previous_raw=previous_raw,
                actual_raw=actual_raw,
                forecast=_safe_parse_optional_field(forecast_raw, indicator_key),
                previous=_safe_parse_optional_field(previous_raw, indicator_key),
                actual=_safe_parse_optional_field(actual_raw, indicator_key),
                indicator_key=indicator_key,
                bundle_key=bundle_key,
                provider=self.provider_name,
                category=category,
                xau_impact_label=xau_impact_label,
            )
            if category == EventCategory.BANK_HOLIDAY:
                bank_holidays.append(evt)
                if curr == "USD":
                    parsed_events.append(evt)
            else:
                parsed_events.append(evt)

        parsed_events.sort(key=lambda evt: (evt.timestamp_utc, evt.title))
        bank_holidays.sort(key=lambda evt: (evt.timestamp_utc, evt.country))
        return tuple(parsed_events), tuple(bank_holidays)

    def fetch_schedule(
        self,
        *,
        force_refresh: bool = False,
        reference_utc: Optional[datetime] = None,
    ) -> ScheduleFetchResult:
        """Ambil jadwal USD & Bank Holiday utama dengan cache 20 menit + fallback stale cache."""
        current_utc = reference_utc if reference_utc is not None else now_utc()
        cached_at, cached_rows = self._read_cache()
        warnings_list: list[str] = []

        if (
            not force_refresh
            and cached_rows is not None
            and cached_at is not None
            and (current_utc - cached_at).total_seconds() < self.ttl_seconds
        ):
            events, holidays = self._parse_ff_events(cached_rows)
            suggest_thin, thin_alert, detected_hols = find_thin_liquidity_holidays(
                holidays, reference_utc=current_utc
            )
            return ScheduleFetchResult(
                provider=self.provider_name,
                events=events,
                groups=group_events_by_timestamp(events),
                from_cache=True,
                is_stale_cache=False,
                fetched_at_utc=cached_at,
                warnings=(),
                bank_holidays=holidays,
                suggest_thin_liquidity=suggest_thin,
                thin_liquidity_alert=thin_alert,
                detected_holidays=detected_hols,
            )

        fetch_error: Optional[str] = None
        try:
            response = self._session.get(
                self.calendar_url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=PROVIDER_TIMEOUT,
            )
            if response.status_code == 429:
                fetch_error = "ForexFactory membatasi permintaan (HTTP 429)."
            elif response.status_code != 200:
                fetch_error = f"ForexFactory mengembalikan HTTP {response.status_code}."
            else:
                payload = response.json()
                if not isinstance(payload, list):
                    fetch_error = "ForexFactory mengembalikan format JSON tidak sesuai."
                else:
                    self._write_cache(payload, current_utc)
                    events, holidays = self._parse_ff_events(payload)
                    suggest_thin, thin_alert, detected_hols = find_thin_liquidity_holidays(
                        holidays, reference_utc=current_utc
                    )
                    return ScheduleFetchResult(
                        provider=self.provider_name,
                        events=events,
                        groups=group_events_by_timestamp(events),
                        from_cache=False,
                        is_stale_cache=False,
                        fetched_at_utc=current_utc,
                        warnings=(),
                        bank_holidays=holidays,
                        suggest_thin_liquidity=suggest_thin,
                        thin_liquidity_alert=thin_alert,
                        detected_holidays=detected_hols,
                    )
        except (requests.RequestException, ValueError) as exc:
            fetch_error = f"Gagal mengambil data ForexFactory: {sanitize_secrets(str(exc))}"

        if cached_rows is not None:
            stale_ts = format_wib(cached_at) if cached_at is not None else "waktu tidak diketahui"
            warnings_list.append(
                f"PERINGATAN: {fetch_error} Menggunakan cache lama dari {stale_ts}."
            )
            events, holidays = self._parse_ff_events(cached_rows)
            suggest_thin, thin_alert, detected_hols = find_thin_liquidity_holidays(
                holidays, reference_utc=current_utc
            )
            return ScheduleFetchResult(
                provider=self.provider_name,
                events=events,
                groups=group_events_by_timestamp(events),
                from_cache=True,
                is_stale_cache=True,
                fetched_at_utc=cached_at,
                warnings=tuple(warnings_list),
                bank_holidays=holidays,
                suggest_thin_liquidity=suggest_thin,
                thin_liquidity_alert=thin_alert,
                detected_holidays=detected_hols,
            )

        warnings_list.append(
            f"PERINGATAN: {fetch_error} Tidak ada cache jadwal; lanjutkan dengan input manual."
        )
        return ScheduleFetchResult(
            provider=self.provider_name,
            events=(),
            groups=(),
            from_cache=False,
            is_stale_cache=False,
            fetched_at_utc=None,
            warnings=tuple(warnings_list),
        )


class FinnhubProvider(BaseCalendarProvider):
    """Adapter kalender ekonomi berbayar opsional untuk auto-polling Finnhub."""

    provider_name = "finnhub"
    endpoint = "https://finnhub.io/api/v1/calendar/economic"

    def __init__(
        self,
        api_key: str,
        *,
        session: Optional[requests.Session] = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._session = session if session is not None else requests.Session()

    def _query_raw(self, from_date: str, to_date: str) -> list[dict[str, Any]]:
        if not self._api_key:
            raise ProviderFallbackError(
                "FINNHUB_API_KEY belum diisi; beralih ke Mode Input Manual Cepat."
            )
        try:
            response = self._session.get(
                self.endpoint,
                params={"from": from_date, "to": to_date, "token": self._api_key},
                headers={"User-Agent": USER_AGENT},
                timeout=POLL_HTTP_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise ProviderFallbackError(
                f"Gangguan jaringan/timeout Finnhub: {sanitize_secrets(str(exc), [self._api_key])}"
            ) from exc

        if response.status_code in (401, 403, 429):
            raise ProviderFallbackError(
                f"Finnhub menolak permintaan (HTTP {response.status_code} — endpoint premium/limit); "
                f"beralih ke Mode Input Manual Cepat.",
                status_code=response.status_code,
            )
        if response.status_code != 200:
            raise ProviderFallbackError(
                f"Finnhub API HTTP {response.status_code}: "
                f"{sanitize_secrets(response.text[:200], [self._api_key])}",
                status_code=response.status_code,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderFallbackError("Finnhub mengembalikan JSON tidak valid.") from exc

        rows = data.get("economicCalendar", []) if isinstance(data, dict) else []
        return rows if isinstance(rows, list) else []

    def _parse_rows(self, rows: list[dict[str, Any]]) -> tuple[CalendarEvent, ...]:
        events: list[CalendarEvent] = []
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            curr = _normalize_country_currency(str(row.get("country", "")))
            if curr != "USD":
                continue

            title = str(row.get("event", "")).strip()
            impact = str(row.get("impact", "")).strip()
            indicator_key = map_event_title_to_indicator(title)
            category, xau_impact_label, bundle_key = classify_xau_event(
                title, curr, impact, indicator_key
            )
            if category in (EventCategory.SECONDARY_MACRO, EventCategory.IGNORED) and impact.lower() != "high":
                continue

            raw_time = str(row.get("time", "")).strip()
            if not raw_time:
                continue
            try:
                ts_utc = parse_iso_timestamp(raw_time.replace(" ", "T"))
            except ValueError:
                continue

            actual_val = row.get("actual")
            estimate_val = row.get("estimate")
            prev_val = row.get("prev")

            events.append(
                CalendarEvent(
                    event_id=f"finnhub:{ts_utc.strftime('%Y%m%dT%H%M')}:{idx}:{_normalize_title(title)}",
                    title=title,
                    country="USD",
                    impact=impact.capitalize() if impact else "Unknown",
                    timestamp_utc=ts_utc,
                    timestamp_et=format_et(ts_utc),
                    timestamp_wib=format_wib(ts_utc),
                    forecast_raw="" if estimate_val is None else str(estimate_val),
                    previous_raw="" if prev_val is None else str(prev_val),
                    actual_raw="" if actual_val is None else str(actual_val),
                    forecast=_safe_parse_optional_field(estimate_val, indicator_key),
                    previous=_safe_parse_optional_field(prev_val, indicator_key),
                    actual=_safe_parse_optional_field(actual_val, indicator_key),
                    indicator_key=indicator_key,
                    bundle_key=bundle_key,
                    provider=self.provider_name,
                    category=category,
                    xau_impact_label=xau_impact_label,
                )
            )
        events.sort(key=lambda evt: (evt.timestamp_utc, evt.title))
        return tuple(events)

    def fetch_schedule(self, *, force_refresh: bool = False) -> ScheduleFetchResult:
        _ = force_refresh
        today = now_utc().date()
        rows = self._query_raw(today.isoformat(), (today + timedelta(days=7)).isoformat())
        events = self._parse_rows(rows)
        return ScheduleFetchResult(
            provider=self.provider_name,
            events=events,
            groups=group_events_by_timestamp(events),
            from_cache=False,
            is_stale_cache=False,
            fetched_at_utc=now_utc(),
            warnings=(),
        )

    def fetch_live_actuals(
        self,
        bundle: ReleaseBundleSpec,
        target_ts_utc: datetime,
    ) -> dict[str, IndicatorReading]:
        from_day = (target_ts_utc.date() - timedelta(days=1)).isoformat()
        to_day = (target_ts_utc.date() + timedelta(days=1)).isoformat()
        rows = self._query_raw(from_day, to_day)
        events = self._parse_rows(rows)
        return _extract_readings_for_timestamp(events, bundle, target_ts_utc)


class TradingEconomicsProvider(BaseCalendarProvider):
    """Adapter kalender ekonomi berbayar opsional untuk auto-polling TradingEconomics."""

    provider_name = "tradingeconomics"
    endpoint = "https://api.tradingeconomics.com/calendar/country/united%20states"

    def __init__(
        self,
        api_key: str,
        *,
        session: Optional[requests.Session] = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._session = session if session is not None else requests.Session()

    def _query_raw(self, from_date: str, to_date: str) -> list[dict[str, Any]]:
        if not self._api_key:
            raise ProviderFallbackError(
                "TRADINGECONOMICS_API_KEY belum diisi; beralih ke Mode Input Manual Cepat."
            )
        url = f"{self.endpoint}/{from_date}/{to_date}"
        try:
            response = self._session.get(
                url,
                params={"c": self._api_key, "f": "json"},
                headers={"User-Agent": USER_AGENT},
                timeout=POLL_HTTP_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise ProviderFallbackError(
                "Gangguan jaringan/timeout TradingEconomics: "
                f"{sanitize_secrets(str(exc), [self._api_key])}"
            ) from exc

        if response.status_code in (401, 403, 410, 429):
            raise ProviderFallbackError(
                f"TradingEconomics menolak permintaan (HTTP {response.status_code}); "
                f"beralih ke Mode Input Manual Cepat.",
                status_code=response.status_code,
            )
        if response.status_code != 200:
            raise ProviderFallbackError(
                f"TradingEconomics API HTTP {response.status_code}: "
                f"{sanitize_secrets(response.text[:200], [self._api_key])}",
                status_code=response.status_code,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderFallbackError("TradingEconomics mengembalikan JSON tidak valid.") from exc
        return payload if isinstance(payload, list) else []

    def _parse_rows(self, rows: list[dict[str, Any]]) -> tuple[CalendarEvent, ...]:
        events: list[CalendarEvent] = []
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            title = str(row.get("Event", "")).strip()
            importance = row.get("Importance")
            impact = "High" if str(importance) == "3" else "Medium"
            indicator_key = map_event_title_to_indicator(title)
            category, xau_impact_label, bundle_key = classify_xau_event(
                title, "USD", impact, indicator_key
            )
            if category in (EventCategory.SECONDARY_MACRO, EventCategory.IGNORED) and impact != "High":
                continue

            raw_date = str(row.get("Date", "")).strip()
            if not raw_date:
                continue
            try:
                ts_utc = parse_iso_timestamp(raw_date)
            except ValueError:
                continue

            actual_val = row.get("Actual")
            forecast_val = row.get("Forecast")
            prev_val = row.get("Previous")

            events.append(
                CalendarEvent(
                    event_id=f"te:{ts_utc.strftime('%Y%m%dT%H%M')}:{idx}:{_normalize_title(title)}",
                    title=title,
                    country="USD",
                    impact=impact,
                    timestamp_utc=ts_utc,
                    timestamp_et=format_et(ts_utc),
                    timestamp_wib=format_wib(ts_utc),
                    forecast_raw="" if forecast_val is None else str(forecast_val),
                    previous_raw="" if prev_val is None else str(prev_val),
                    actual_raw="" if actual_val is None else str(actual_val),
                    forecast=_safe_parse_optional_field(forecast_val, indicator_key),
                    previous=_safe_parse_optional_field(prev_val, indicator_key),
                    actual=_safe_parse_optional_field(actual_val, indicator_key),
                    indicator_key=indicator_key,
                    bundle_key=bundle_key,
                    provider=self.provider_name,
                    category=category,
                    xau_impact_label=xau_impact_label,
                )
            )
        events.sort(key=lambda evt: (evt.timestamp_utc, evt.title))
        return tuple(events)

    def fetch_schedule(self, *, force_refresh: bool = False) -> ScheduleFetchResult:
        _ = force_refresh
        today = now_utc().date()
        rows = self._query_raw(today.isoformat(), (today + timedelta(days=7)).isoformat())
        events = self._parse_rows(rows)
        return ScheduleFetchResult(
            provider=self.provider_name,
            events=events,
            groups=group_events_by_timestamp(events),
            from_cache=False,
            is_stale_cache=False,
            fetched_at_utc=now_utc(),
            warnings=(),
        )

    def fetch_live_actuals(
        self,
        bundle: ReleaseBundleSpec,
        target_ts_utc: datetime,
    ) -> dict[str, IndicatorReading]:
        from_day = (target_ts_utc.date() - timedelta(days=1)).isoformat()
        to_day = (target_ts_utc.date() + timedelta(days=1)).isoformat()
        rows = self._query_raw(from_day, to_day)
        events = self._parse_rows(rows)
        return _extract_readings_for_timestamp(events, bundle, target_ts_utc)


class ManualCalendarProvider(BaseCalendarProvider):
    """Provider offline saat CALENDAR_PROVIDER=manual."""

    provider_name = "manual"

    def fetch_schedule(self, *, force_refresh: bool = False) -> ScheduleFetchResult:
        _ = force_refresh
        return ScheduleFetchResult(
            provider=self.provider_name,
            events=(),
            groups=(),
            from_cache=False,
            is_stale_cache=False,
            fetched_at_utc=now_utc(),
            warnings=("Mode kalender manual aktif: tidak mengambil jadwal dari internet.",),
        )


def _extract_readings_for_timestamp(
    events: Sequence[CalendarEvent],
    bundle: ReleaseBundleSpec,
    target_ts_utc: datetime,
    *,
    tolerance_minutes: int = 15,
) -> dict[str, IndicatorReading]:
    """Cocokkan event provider terdekat dengan target_ts_utc menjadi IndicatorReading."""
    best_by_key: dict[str, tuple[tuple[int, float], IndicatorReading]] = {}
    for evt in events:
        if evt.indicator_key is None or evt.indicator_key not in bundle.weights:
            continue
        delta_s = abs((evt.timestamp_utc - target_ts_utc).total_seconds())
        if delta_s > tolerance_minutes * 60:
            continue

        rank = (0 if evt.actual is not None else 1, delta_s)
        effective_revised = (
            evt.revised_previous if evt.revised_previous is not None else evt.previous
        )
        reading = IndicatorReading(
            indicator_key=evt.indicator_key,
            actual=evt.actual,
            forecast=evt.forecast,
            old_previous=evt.previous,
            revised_previous=effective_revised,
        )
        prev_best = best_by_key.get(evt.indicator_key)
        if prev_best is None or rank < prev_best[0]:
            best_by_key[evt.indicator_key] = (rank, reading)

    return {key: pair[1] for key, pair in best_by_key.items()}


def create_provider(settings: AppSettings) -> BaseCalendarProvider:
    """Buat instance adapter kalender sesuai konfigurasi CALENDAR_PROVIDER."""
    if settings.calendar_provider == CalendarProviderType.BIQUOTE:
        return BiquoteProvider(settings.biquote_cache_path)
    if settings.calendar_provider == CalendarProviderType.FINNHUB:
        return FinnhubProvider(settings.finnhub_api_key)
    if settings.calendar_provider == CalendarProviderType.TRADINGECONOMICS:
        return TradingEconomicsProvider(settings.tradingeconomics_api_key)
    if settings.calendar_provider == CalendarProviderType.MANUAL:
        return ManualCalendarProvider()
    return ForexFactoryProvider(settings.ff_cache_path)


def fetch_enriched_schedule(
    settings: AppSettings,
    *,
    force_refresh: bool = False,
    reference_utc: Optional[datetime] = None,
) -> ScheduleFetchResult:
    """Ambil jadwal utama & lakukan cross-enrichment ringan dengan ForexFactory (cache 20m)."""
    if settings.calendar_provider == CalendarProviderType.MANUAL:
        return ManualCalendarProvider().fetch_schedule(force_refresh=force_refresh)

    ff_provider = ForexFactoryProvider(settings.ff_cache_path)
    if settings.calendar_provider == CalendarProviderType.FOREXFACTORY:
        return ff_provider.fetch_schedule(force_refresh=force_refresh, reference_utc=reference_utc)

    primary_provider = create_provider(settings)
    try:
        if isinstance(primary_provider, BiquoteProvider):
            primary_schedule = primary_provider.fetch_schedule(
                force_refresh=force_refresh,
                reference_utc=reference_utc,
            )
        else:
            primary_schedule = primary_provider.fetch_schedule(force_refresh=force_refresh)
    except ProviderFallbackError as exc:
        ff_only = ff_provider.fetch_schedule(force_refresh=force_refresh, reference_utc=reference_utc)
        combined = (f"PERINGATAN: {exc} Menggunakan jadwal ForexFactory.", *ff_only.warnings)
        return replace(ff_only, warnings=combined)

    # Cross-enrichment ringan memakai cache disk 20 menit ForexFactory (anti-429)
    ff_schedule = ff_provider.fetch_schedule(force_refresh=False, reference_utc=reference_utc)
    if not primary_schedule.events and ff_schedule.events:
        combined = (*primary_schedule.warnings, *ff_schedule.warnings)
        return replace(ff_schedule, warnings=combined)

    return enrich_schedule_with_forexfactory(
        primary_schedule,
        ff_schedule,
        reference_utc=reference_utc,
    )


def _read_live_guard_timestamp(settings: AppSettings, guard_key: str) -> Optional[datetime]:
    """Baca timestamp refresh live terakhir dari memori atau state disk (/tmp di Vercel)."""
    mem_dt = _LAST_LIVE_REFRESH_UTC.get(guard_key)
    guard_path = settings.state_dir / "live_refresh_guard.json"
    disk_data = safe_read_json(guard_path, default={})
    disk_dt: Optional[datetime] = None
    if isinstance(disk_data, dict):
        raw_ts = disk_data.get(guard_key)
        if isinstance(raw_ts, str):
            try:
                disk_dt = parse_iso_timestamp(raw_ts)
            except ValueError:
                disk_dt = None
    if mem_dt is not None and disk_dt is not None:
        return max(mem_dt, disk_dt)
    return mem_dt or disk_dt


def _write_live_guard_timestamp(
    settings: AppSettings,
    guard_key: str,
    ts_utc: datetime,
) -> None:
    """Simpan timestamp refresh live terakhir ke memori & disk secara tahan error."""
    _LAST_LIVE_REFRESH_UTC[guard_key] = ts_utc
    guard_path = settings.state_dir / "live_refresh_guard.json"
    existing = safe_read_json(guard_path, default={})
    payload = dict(existing) if isinstance(existing, dict) else {}
    payload[guard_key] = ts_utc.isoformat()
    try:
        atomic_write_json(guard_path, payload)
    except OSError:
        return


def fetch_live_enriched_schedule(
    settings: AppSettings,
    *,
    force_refresh: bool = False,
    min_refresh_interval_sec: int = LIVE_MIN_REFRESH_INTERVAL_SECONDS,
    reference_utc: Optional[datetime] = None,
) -> ScheduleFetchResult:
    """Polling live terkendali dengan penjaga rate-limit (default 10 detik) & fallback aman.

    Walau banyak tab browser mengirim `force_refresh=True` bersamaan, upstream Biquote /
    ForexFactory tidak akan dipanggil lebih dari 1 kali per `min_refresh_interval_sec` detik.
    """
    current_utc = reference_utc if reference_utc is not None else now_utc()
    guard_key = f"live:{settings.calendar_provider.value}"
    last_refresh = _read_live_guard_timestamp(settings, guard_key)

    effective_force = force_refresh
    throttled = False
    if force_refresh and last_refresh is not None:
        elapsed_s = (current_utc - last_refresh).total_seconds()
        if elapsed_s < min_refresh_interval_sec:
            effective_force = False
            throttled = True

    try:
        if throttled:
            # Saat cooldown 10 detik aktif, baca snapshot cache langsung tanpa bypass HTTP
            if settings.calendar_provider == CalendarProviderType.BIQUOTE:
                bq = BiquoteProvider(settings.biquote_cache_path)
                cached_at, cached_rows = bq._read_cache()
                if cached_rows is not None:
                    evts, hols = bq._parse_rows(cached_rows)
                    primary_snap = ScheduleFetchResult(
                        provider=bq.provider_name,
                        events=evts,
                        groups=group_events_by_timestamp(evts),
                        from_cache=True,
                        is_stale_cache=False,
                        fetched_at_utc=cached_at,
                        bank_holidays=hols,
                    )
                    ff = ForexFactoryProvider(settings.ff_cache_path)
                    ff_at, ff_rows = ff._read_cache()
                    if ff_rows is not None:
                        ff_evts, ff_hols = ff._parse_ff_events(ff_rows)
                        ff_snap = ScheduleFetchResult(
                            provider=ff.provider_name,
                            events=ff_evts,
                            groups=group_events_by_timestamp(ff_evts),
                            from_cache=True,
                            is_stale_cache=False,
                            fetched_at_utc=ff_at,
                            bank_holidays=ff_hols,
                        )
                        return enrich_schedule_with_forexfactory(
                            primary_snap, ff_snap, reference_utc=current_utc
                        )
                    suggest_thin, thin_alert, detected_hols = find_thin_liquidity_holidays(
                        hols, reference_utc=current_utc
                    )
                    return replace(
                        primary_snap,
                        suggest_thin_liquidity=suggest_thin,
                        thin_liquidity_alert=thin_alert,
                        detected_holidays=detected_hols,
                    )
            elif settings.calendar_provider == CalendarProviderType.FOREXFACTORY:
                ff = ForexFactoryProvider(settings.ff_cache_path)
                ff_at, ff_rows = ff._read_cache()
                if ff_rows is not None:
                    ff_evts, ff_hols = ff._parse_ff_events(ff_rows)
                    suggest_thin, thin_alert, detected_hols = find_thin_liquidity_holidays(
                        ff_hols, reference_utc=current_utc
                    )
                    return ScheduleFetchResult(
                        provider=ff.provider_name,
                        events=ff_evts,
                        groups=group_events_by_timestamp(ff_evts),
                        from_cache=True,
                        is_stale_cache=False,
                        fetched_at_utc=ff_at,
                        bank_holidays=ff_hols,
                        suggest_thin_liquidity=suggest_thin,
                        thin_liquidity_alert=thin_alert,
                        detected_holidays=detected_hols,
                    )

        schedule = fetch_enriched_schedule(
            settings,
            force_refresh=effective_force,
            reference_utc=current_utc,
        )
        if not schedule.from_cache:
            _write_live_guard_timestamp(settings, guard_key, current_utc)
        elif effective_force:
            # Tetap catat percobaan refresh paksa agar error/429 tidak dibombardir ulang tiap detik
            _write_live_guard_timestamp(settings, guard_key, current_utc)
        return schedule
    except Exception as exc:
        safe_err = sanitize_secrets(str(exc), settings.secret_values())
        return ScheduleFetchResult(
            provider=settings.calendar_provider.value,
            events=(),
            groups=(),
            from_cache=False,
            is_stale_cache=True,
            fetched_at_utc=None,
            warnings=(f"PERINGATAN: Gagal menyegarkan jadwal live ({safe_err}).",),
        )


def _parse_dec_safe(raw_val: Any, unit: UnitType) -> Optional[Decimal]:
    """Parse angka kalender (int/float/str/Decimal) secara aman menjadi Decimal."""
    if raw_val is None:
        return None
    if isinstance(raw_val, str) and not raw_val.strip():
        return None
    try:
        parsed = parse_economic_value(raw_val, unit)
        return parsed.value if parsed is not None else None
    except ValueError:
        return None


def _extract_raw_usd_released_records(
    settings: AppSettings,
) -> list[dict[str, Any]]:
    """Baca seluruh event USD yang sudah rilis (actual & forecast ada) dari cache Biquote & FF."""
    records: list[dict[str, Any]] = []

    bq = BiquoteProvider(settings.biquote_cache_path)
    _, bq_rows = bq._read_cache()
    if bq_rows:
        for row in bq_rows:
            if not isinstance(row, dict):
                continue
            curr = _normalize_country_currency(
                str(row.get("countryCode", "")),
                str(row.get("currency", "")),
            )
            if curr != "USD":
                continue
            if row.get("actual") is None or row.get("forecast") is None:
                continue
            raw_time = str(row.get("time", "")).strip()
            if not raw_time:
                continue
            try:
                ts_utc = parse_iso_timestamp(raw_time)
            except ValueError:
                continue
            unit_s = str(row.get("unit") or "none")
            mult_s = str(row.get("multiplier") or "none")
            records.append(
                {
                    "title": str(row.get("name", "")).strip(),
                    "timestamp_utc": ts_utc,
                    "actual_raw": row.get("actual"),
                    "forecast_raw": row.get("forecast"),
                    "actual_disp": bq._format_raw_display(row.get("actual"), unit_s, mult_s),
                    "forecast_disp": bq._format_raw_display(row.get("forecast"), unit_s, mult_s),
                    "multiplier": mult_s.strip().lower(),
                    "unit": unit_s.strip().lower(),
                    "source": "biquote",
                }
            )

    ff = ForexFactoryProvider(settings.ff_cache_path)
    _, ff_rows = ff._read_cache()
    if ff_rows:
        for row in ff_rows:
            if not isinstance(row, dict):
                continue
            if _normalize_country_currency(str(row.get("country", ""))) != "USD":
                continue
            act_s = str(row.get("actual", "") or "").strip()
            fcst_s = str(row.get("forecast", "") or "").strip()
            if not act_s or not fcst_s:
                continue
            raw_date = str(row.get("date", "")).strip()
            if not raw_date:
                continue
            try:
                ts_utc = parse_iso_timestamp(raw_date)
            except ValueError:
                continue
            records.append(
                {
                    "title": str(row.get("title", "")).strip(),
                    "timestamp_utc": ts_utc,
                    "actual_raw": act_s,
                    "forecast_raw": fcst_s,
                    "actual_disp": act_s,
                    "forecast_disp": fcst_s,
                    "multiplier": "",
                    "unit": "",
                    "source": "forexfactory",
                }
            )

    records.sort(key=lambda r: (r["timestamp_utc"], 0 if r["source"] == "biquote" else 1), reverse=True)
    return records


def _parse_leading_pair(
    rec: dict[str, Any],
    unit: UnitType,
) -> tuple[Optional[Decimal], Optional[Decimal]]:
    """Parse (actual, forecast) Decimal dengan normalisasi multiplier Biquote (K/M)."""
    act = _parse_dec_safe(rec.get("actual_raw"), unit)
    fcst = _parse_dec_safe(rec.get("forecast_raw"), unit)
    if act is None or fcst is None:
        return None, None
    mult = str(rec.get("multiplier", "")).lower()
    if unit == UnitType.THOUSANDS:
        if mult == "millions":
            act = act * Decimal("1000")
            fcst = fcst * Decimal("1000")
        elif mult == "billions":
            act = act * Decimal("1000000")
            fcst = fcst * Decimal("1000000")
        elif mult in ("none", "") and (abs(act) >= Decimal("10000") or abs(fcst) >= Decimal("10000")):
            act = act / Decimal("1000")
            fcst = fcst / Decimal("1000")
    return act, fcst


def _classify_leading_records(
    records: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Klasifikasikan indikator pendukung pra-rilis menggunakan aritmatika Decimal murni."""
    results: list[dict[str, Any]] = []
    matched_ids: set[str] = set()

    def _emit(
        indicator_id: str,
        pillar: str,
        bias: str,
        rec: dict[str, Any],
        act_str: str,
        fcst_str: str,
    ) -> None:
        if indicator_id in matched_ids:
            return
        matched_ids.add(indicator_id)
        results.append(
            {
                "indicator_id": indicator_id,
                "pillar": pillar,
                "bias": bias,
                "note": f"{act_str} vs Fcst {fcst_str}",
                "title": rec["title"],
                "released_at_wib": format_wib(rec["timestamp_utc"]),
                "auto_source": "KALENDER",
            }
        )

    def _find_latest(predicate: Callable[[str], bool]) -> Optional[dict[str, Any]]:
        for rec in records:
            if predicate(_normalize_title(str(rec.get("title", "")))):
                return rec
        return None

    # --- PILLAR 1: LABOR ---
    # 1. ADP Non-Farm Employment (>= +15K HAWKISH, <= -15K DOVISH)
    adp_rec = _find_latest(
        lambda t: "adp" in t and ("employment" in t or "non-farm" in t or "nonfarm" in t)
    )
    if adp_rec is not None:
        act, fcst = _parse_leading_pair(adp_rec, UnitType.THOUSANDS)
        if act is not None and fcst is not None:
            diff = act - fcst
            if diff >= LEADING_ADP_DIFF_THRESHOLD:
                bias = "HAWKISH"
            elif diff <= -LEADING_ADP_DIFF_THRESHOLD:
                bias = "DOVISH"
            else:
                bias = "NEUTRAL"
            _emit(
                "ADP_NFP",
                "LABOR",
                bias,
                adp_rec,
                adp_rec["actual_disp"] or f"{act}K",
                adp_rec["forecast_disp"] or f"{fcst}K",
            )

    # 2. Initial Jobless Claims (polaritas terbalik: <= -5K HAWKISH, >= +5K DOVISH)
    claims_rec = _find_latest(
        lambda t: ("initial jobless claims" in t or "unemployment claims" in t)
        and "continuing" not in t
        and "4-week" not in t
    )
    if claims_rec is not None:
        act, fcst = _parse_leading_pair(claims_rec, UnitType.THOUSANDS)
        if act is not None and fcst is not None:
            diff = act - fcst
            if diff <= -LEADING_CLAIMS_DIFF_THRESHOLD:
                bias = "HAWKISH"
            elif diff >= LEADING_CLAIMS_DIFF_THRESHOLD:
                bias = "DOVISH"
            else:
                bias = "NEUTRAL"
            _emit(
                "CLAIMS_4W_TREND",
                "LABOR",
                bias,
                claims_rec,
                claims_rec["actual_disp"] or f"{act}K",
                claims_rec["forecast_disp"] or f"{fcst}K",
            )

    # 3. ISM Manufacturing / Services PMI (digunakan di LABOR & GROWTH)
    ism_rec = _find_latest(
        lambda t: ("ism manufacturing pmi" in t or "ism services pmi" in t or "ism non-manufacturing pmi" in t)
        and "prices" not in t
        and "employment" not in t
        and "new orders" not in t
    )
    if ism_rec is not None:
        act, fcst = _parse_leading_pair(ism_rec, UnitType.INDEX)
        if act is not None and fcst is not None:
            if act > fcst and act >= LEADING_PMI_NEUTRAL_LEVEL:
                bias = "HAWKISH"
            elif act < fcst or act < LEADING_PMI_NEUTRAL_LEVEL:
                bias = "DOVISH"
            else:
                bias = "NEUTRAL"
            _emit(
                "ISM_EMPLOYMENT",
                "LABOR",
                bias,
                ism_rec,
                str(ism_rec["actual_disp"] or act),
                str(ism_rec["forecast_disp"] or fcst),
            )
            _emit(
                "ISM_PMI_TREND",
                "GROWTH",
                bias,
                ism_rec,
                str(ism_rec["actual_disp"] or act),
                str(ism_rec["forecast_disp"] or fcst),
            )

    # 4. JOLTS Job Openings (>= +0.15M HAWKISH, <= -0.15M DOVISH)
    jolts_rec = _find_latest(lambda t: "jolts" in t and "job openings" in t)
    if jolts_rec is not None:
        act, fcst = _parse_leading_pair(jolts_rec, UnitType.THOUSANDS)
        if act is not None and fcst is not None:
            if abs(act) >= Decimal("100") or abs(fcst) >= Decimal("100"):
                act = act / Decimal("1000")
                fcst = fcst / Decimal("1000")
            diff = act - fcst
            if diff >= LEADING_JOLTS_DIFF_THRESHOLD:
                bias = "HAWKISH"
            elif diff <= -LEADING_JOLTS_DIFF_THRESHOLD:
                bias = "DOVISH"
            else:
                bias = "NEUTRAL"
            _emit(
                "JOLTS_OPENINGS",
                "LABOR",
                bias,
                jolts_rec,
                str(jolts_rec["actual_disp"] or f"{act}M"),
                str(jolts_rec["forecast_disp"] or f"{fcst}M"),
            )

    # --- PILLAR 2 (CPI_PPI) & PILLAR 3 (PCE) ---
    ppi_rec = _find_latest(
        lambda t: "core ppi m/m" in t or "core producer price index m/m" in t
    ) or _find_latest(
        lambda t: ("ppi m/m" in t or "producer price index m/m" in t) and "core" not in t
    )
    if ppi_rec is not None:
        act, fcst = _parse_leading_pair(ppi_rec, UnitType.PERCENT)
        if act is not None and fcst is not None:
            bias = "HAWKISH" if act > fcst else ("DOVISH" if act < fcst else "NEUTRAL")
            _emit(
                "RECENT_PPI_RESULT",
                "CPI_PPI",
                bias,
                ppi_rec,
                str(ppi_rec["actual_disp"] or f"{act}%"),
                str(ppi_rec["forecast_disp"] or f"{fcst}%"),
            )
            _emit(
                "RECENT_PPI_FOR_PCE",
                "PCE",
                bias,
                ppi_rec,
                str(ppi_rec["actual_disp"] or f"{act}%"),
                str(ppi_rec["forecast_disp"] or f"{fcst}%"),
            )

    ism_prices_rec = _find_latest(
        lambda t: "ism" in t and "prices" in t
    )
    if ism_prices_rec is not None:
        act, fcst = _parse_leading_pair(ism_prices_rec, UnitType.INDEX)
        if act is not None and fcst is not None:
            bias = "HAWKISH" if act > fcst else ("DOVISH" if act < fcst else "NEUTRAL")
            _emit(
                "ISM_PRICES_PAID",
                "CPI_PPI",
                bias,
                ism_prices_rec,
                str(ism_prices_rec["actual_disp"] or act),
                str(ism_prices_rec["forecast_disp"] or fcst),
            )

    cpi_rec = _find_latest(
        lambda t: "core cpi m/m" in t or "core consumer price index m/m" in t
    ) or _find_latest(
        lambda t: ("cpi m/m" in t or "consumer price index m/m" in t)
        and "core" not in t
        and "n.s.a." not in t
    )
    if cpi_rec is not None:
        act, fcst = _parse_leading_pair(cpi_rec, UnitType.PERCENT)
        if act is not None and fcst is not None:
            bias = "HAWKISH" if act > fcst else ("DOVISH" if act < fcst else "NEUTRAL")
            _emit(
                "RECENT_CPI_RESULT",
                "PCE",
                bias,
                cpi_rec,
                str(cpi_rec["actual_disp"] or f"{act}%"),
                str(cpi_rec["forecast_disp"] or f"{fcst}%"),
            )

    # --- PILLAR 4: GROWTH ---
    conf_rec = _find_latest(
        lambda t: "consumer confidence" in t
        or "uom consumer sentiment" in t
        or "michigan consumer sentiment" in t
        or "prelim uom consumer sentiment" in t
        or "revised uom consumer sentiment" in t
    )
    if conf_rec is not None:
        act, fcst = _parse_leading_pair(conf_rec, UnitType.INDEX)
        if act is not None and fcst is not None:
            bias = "HAWKISH" if act > fcst else ("DOVISH" if act < fcst else "NEUTRAL")
            _emit(
                "CONSUMER_CONFIDENCE",
                "GROWTH",
                bias,
                conf_rec,
                str(conf_rec["actual_disp"] or act),
                str(conf_rec["forecast_disp"] or fcst),
            )

    return results


def fetch_auto_leading_indicators(
    settings: AppSettings,
    *,
    force_refresh: bool = False,
    reference_utc: Optional[datetime] = None,
) -> tuple[list[dict[str, Any]], ScheduleFetchResult]:
    """Ambil jadwal terenkripsi lalu klasifikasikan seluruh indikator pendukung pra-rilis."""
    schedule = fetch_live_enriched_schedule(
        settings,
        force_refresh=force_refresh,
        reference_utc=reference_utc,
    )
    raw_records = _extract_raw_usd_released_records(settings)
    for evt in schedule.events:
        if evt.actual is None or evt.forecast is None:
            continue
        raw_records.append(
            {
                "title": evt.title,
                "timestamp_utc": evt.timestamp_utc,
                "actual_raw": evt.actual,
                "forecast_raw": evt.forecast,
                "actual_disp": evt.actual_raw or str(evt.actual),
                "forecast_disp": evt.forecast_raw or str(evt.forecast),
                "multiplier": "",
                "unit": "",
                "source": evt.provider,
            }
        )
    raw_records.sort(
        key=lambda r: (r["timestamp_utc"], 0 if r["source"] == "biquote" else 1),
        reverse=True,
    )
    classified = _classify_leading_records(raw_records)
    return classified, schedule


def extract_prefill_for_bundle(
    bundle: ReleaseBundleSpec,
    schedule: ScheduleFetchResult,
    *,
    reference_utc: Optional[datetime] = None,
    allow_past_fallback: bool = True,
    past_grace_minutes: int = 120,
) -> tuple[dict[str, tuple[Optional[Decimal], Optional[Decimal]]], tuple[str, ...], Optional[datetime]]:
    """Ambil pre-fill Forecast & Previous serta peringatan rilis serentak untuk paket."""
    ref_time = reference_utc if reference_utc is not None else now_utc()
    matching_groups = [
        group
        for group in schedule.groups
        if any(evt.indicator_key in bundle.weights for evt in group.events)
    ]
    if not matching_groups:
        return {}, (), None

    upcoming = [
        grp
        for grp in matching_groups
        if grp.timestamp_utc >= ref_time - timedelta(minutes=past_grace_minutes)
    ]
    if upcoming:
        chosen_group = upcoming[0]
    elif allow_past_fallback:
        chosen_group = matching_groups[-1]
    else:
        return {}, (), None

    prefill: dict[str, tuple[Optional[Decimal], Optional[Decimal]]] = {}
    for evt in chosen_group.events:
        if evt.indicator_key is not None and evt.indicator_key in bundle.weights:
            prefill[evt.indicator_key] = (evt.forecast, evt.previous)

    extra_warnings: list[str] = []
    if chosen_group.is_concurrent_high_impact and chosen_group.concurrency_warning:
        extra_warnings.append(chosen_group.concurrency_warning)

    return prefill, tuple(extra_warnings), chosen_group.timestamp_utc


def parse_non_usd_radar_events(
    raw_events: Sequence[dict[str, Any]],
    *,
    include_medium: bool = False,
    currency: str = "ALL",
    provider_name: str = "forexfactory",
) -> tuple[NonUsdRadarEvent, ...]:
    """Parse feed ForexFactory menjadi Radar Berita Non-USD (read-only volatility awareness)."""
    target_curr = currency.strip().upper()
    allowed_impacts = {"high", "medium"} if include_medium else {"high"}
    radar_events: list[NonUsdRadarEvent] = []

    for idx, row in enumerate(raw_events):
        if not isinstance(row, dict):
            continue
        curr = _normalize_country_currency(str(row.get("country", "")))
        if curr not in NON_USD_RADAR_CURRENCIES:
            continue
        if target_curr != "ALL" and curr != target_curr:
            continue

        impact_raw = str(row.get("impact", "")).strip()
        impact_low = impact_raw.lower()
        if impact_low not in allowed_impacts:
            continue

        title = str(row.get("title", "")).strip()
        raw_date = str(row.get("date", "")).strip()
        if not title or not raw_date:
            continue
        try:
            ts_utc = parse_iso_timestamp(raw_date)
        except ValueError:
            continue

        spec = NON_USD_RADAR_CURRENCIES[curr]
        impact_label_id = "TINGGI" if impact_low == "high" else "SEDANG"
        radar_events.append(
            NonUsdRadarEvent(
                event_id=f"radar:{curr}:{ts_utc.strftime('%Y%m%dT%H%M')}:{idx}",
                currency=curr,
                title=title,
                impact=impact_raw or impact_label_id,
                impact_label_id=impact_label_id,
                timestamp_utc=ts_utc,
                timestamp_et=format_et(ts_utc),
                timestamp_wib=format_wib(ts_utc),
                forecast_raw=str(row.get("forecast", "") or "").strip(),
                previous_raw=str(row.get("previous", "") or "").strip(),
                actual_raw=str(row.get("actual", "") or "").strip(),
                affected_pairs=spec.affected_pairs,
                xauusd_indirect_effect=spec.xauusd_indirect_effect,
                provider=provider_name,
            )
        )

    radar_events.sort(key=lambda evt: (evt.timestamp_utc, evt.currency, evt.title))
    return tuple(radar_events)


def fetch_non_usd_radar(
    settings: AppSettings,
    *,
    include_medium: bool = False,
    currency: str = "ALL",
    force_refresh: bool = False,
    reference_utc: Optional[datetime] = None,
    ff_provider: Optional[ForexFactoryProvider] = None,
) -> NonUsdRadarResult:
    """Ambil Radar Berita Non-USD (EUR/GBP/JPY/CNY/AUD/CAD/CHF) dari feed ForexFactory."""
    provider = ff_provider if ff_provider is not None else ForexFactoryProvider(settings.ff_cache_path)
    raw_rows, from_cache, is_stale, fetched_at, warnings_tuple = provider.fetch_raw_events(
        force_refresh=force_refresh,
        reference_utc=reference_utc,
    )
    events = parse_non_usd_radar_events(
        raw_rows,
        include_medium=include_medium,
        currency=currency,
        provider_name=provider.provider_name,
    )
    return NonUsdRadarResult(
        provider=provider.provider_name,
        events=events,
        from_cache=from_cache,
        is_stale_cache=is_stale,
        fetched_at_utc=fetched_at,
        warnings=warnings_tuple,
    )


def find_concurrent_bundles_at_timestamp(
    schedule: ScheduleFetchResult,
    target_ts_utc: Optional[datetime],
) -> tuple[str, ...]:
    """Kembalikan seluruh kunci paket numerik resmi yang rilis serentak pada target_ts_utc."""
    if target_ts_utc is None:
        return ()
    for group in schedule.groups:
        if abs((group.timestamp_utc - target_ts_utc).total_seconds()) <= ENRICH_MATCH_TOLERANCE_SECONDS:
            return tuple(b for b in group.distinct_bundles if b in RELEASE_BUNDLES)
    return ()


def poll_for_bundle_release(
    provider: BaseCalendarProvider,
    bundle: ReleaseBundleSpec,
    target_ts_utc: datetime,
    store: ProcessedEventStore,
    *,
    dry_run: bool = False,
    poll_interval_s: float = 2.0,
    pre_window_s: float = 10.0,
    post_window_s: float = 60.0,
    now_fn: Callable[[], datetime] = now_utc,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[Optional[dict[str, IndicatorReading]], Optional[str]]:
    """Poll provider setiap 2 detik dari T-10s hingga T+60s dengan deduplikasi AUTO_POLL."""
    event_key = ProcessedEventStore.make_event_key(bundle.key, target_ts_utc)
    if store.is_processed(event_key):
        return (
            None,
            f"DUPLICATE_BLOCKED: AUTO_POLL sudah pernah memproses '{event_key}' "
            f"(lihat state/processed_events.json).",
        )

    window_start = target_ts_utc - timedelta(seconds=pre_window_s)
    window_end = target_ts_utc + timedelta(seconds=post_window_s)

    while True:
        current = now_fn()
        if current < window_start:
            wait_s = min((window_start - current).total_seconds(), poll_interval_s)
            sleep_fn(max(wait_s, 0.05))
            continue

        try:
            readings = provider.fetch_live_actuals(bundle, target_ts_utc)
        except ProviderFallbackError as exc:
            return None, f"FALLBACK_TO_MANUAL: {exc}"

        ready_keys = [
            key
            for key, reading in readings.items()
            if reading.actual is not None and reading.forecast is not None
        ]
        all_ready = len(ready_keys) == len(bundle.weights)
        partial_at_deadline = bool(ready_keys) and current >= window_end

        if all_ready or partial_at_deadline:
            store.mark_processed(
                event_key,
                bundle_key=bundle.key,
                provider=provider.provider_name,
                dry_run=dry_run,
            )
            return readings, None

        if current >= window_end:
            return (
                None,
                f"FALLBACK_TO_MANUAL: Auto-poll habis waktu di T+{int(post_window_s)} detik "
                f"tanpa data aktual lengkap untuk {bundle.display_name}.",
            )

        sleep_fn(poll_interval_s)
