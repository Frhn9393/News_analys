"""Utilitas inti: parser Decimal lintas-lokal, konversi zona waktu DST, sensor rahasia, JSON atomik."""

from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import suppress
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Optional, Sequence
from zoneinfo import ZoneInfo

from config import INDICATORS
from models import ParsedValue, PlausibilityResult, UnitType

TZ_ET: ZoneInfo = ZoneInfo("America/New_York")
TZ_WIB: ZoneInfo = ZoneInfo("Asia/Jakarta")
TZ_UTC = timezone.utc

_EMPTY_SENTINELS: frozenset[str] = frozenset(
    {"", "-", "--", "---", "n/a", "na", "null", "none", "tbd"}
)

_UNICODE_MINUS_TABLE = str.maketrans({"\u2212": "-", "\u2013": "-", "\u2014": "-"})

# Pola regex untuk sensor token & API key pada log dan pesan error HTTP
_TELEGRAM_BOT_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_QUERY_SECRET_RE = re.compile(
    r"((?:token|apikey|api_key|key|secret|c)=)([^&\s'\"\\]+)",
    flags=re.IGNORECASE,
)


def quantize_decimal(value: Decimal, places: int = 2) -> Decimal:
    """Bulatkan Decimal secara bersih menggunakan ROUND_HALF_UP (tanpa -0.00)."""
    quantum = Decimal("1") if places <= 0 else Decimal(f"1e-{places}")
    quantized = value.quantize(quantum, rounding=ROUND_HALF_UP)
    if quantized == Decimal("0"):
        return Decimal("0").quantize(quantum, rounding=ROUND_HALF_UP)
    return quantized


def format_signed_decimal(value: Decimal, places: int = 2) -> str:
    """Format Decimal dengan tanda +/- eksplisit dan pembulatan bersih."""
    q = quantize_decimal(value, places=places)
    if q == Decimal("0"):
        return f"{q}"
    sign = "+" if q > Decimal("0") else ""
    return f"{sign}{q}"


def format_indicator_value(value: Optional[Decimal], unit: UnitType) -> str:
    """Format nilai indikator dengan satuan kanonisnya (aman terhadap -0.0)."""
    if value is None:
        return "-"
    clean_val = Decimal("0") if value == Decimal("0") else value
    normalized = clean_val.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    # Pertahankan minimal 1 angka desimal untuk keterbacaan persen & indeks
    if unit in (UnitType.PERCENT, UnitType.INDEX) and "." not in text:
        text = f"{text}.0"
    if unit == UnitType.PERCENT:
        return f"{text}%"
    if unit == UnitType.THOUSANDS:
        return f"{text}K"
    return text


def _normalize_numeric_string(
    num_str: str,
    canonical_unit: UnitType,
) -> tuple[str, bool]:
    """Normalisasi pemisah desimal & ribuan (US/Eropa/Indonesia) ke format Decimal.

    Mengembalikan (string_decimal_bersih, apakah_memakai_pemisah_ribuan).
    """
    if not num_str:
        raise ValueError("Bagian angka kosong.")

    sign = ""
    body = num_str
    if body[0] in ("+", "-"):
        sign = "-" if body[0] == "-" else ""
        body = body[1:]

    if not body or not any(ch.isdigit() for ch in body):
        raise ValueError(f"Tidak ada angka valid pada input '{num_str}'.")

    if re.search(r"[^0-9.,]", body):
        raise ValueError(f"Karakter tidak didukung pada input '{num_str}'.")

    has_comma = "," in body
    has_dot = "." in body
    had_thousands_sep = False

    if has_comma and has_dot:
        last_comma = body.rfind(",")
        last_dot = body.rfind(".")
        if last_dot > last_comma:
            # Gaya US/UK: 1,250.50 -> koma ribuan, titik desimal
            int_part, frac_part = body.rsplit(".", 1)
            if "." in int_part:
                raise ValueError(f"Titik desimal ganda pada '{num_str}'.")
            groups = int_part.split(",")
            if not all(len(g) == 3 for g in groups[1:]) or not groups[0]:
                raise ValueError(f"Format pengelompokan ribuan salah pada '{num_str}'.")
            cleaned = "".join(groups) + "." + frac_part
            had_thousands_sep = True
        else:
            # Gaya Indonesia/Eropa: 1.250,50 -> titik ribuan, koma desimal
            int_part, frac_part = body.rsplit(",", 1)
            if "," in int_part:
                raise ValueError(f"Koma desimal ganda pada '{num_str}'.")
            groups = int_part.split(".")
            if not all(len(g) == 3 for g in groups[1:]) or not groups[0]:
                raise ValueError(f"Format pengelompokan ribuan salah pada '{num_str}'.")
            cleaned = "".join(groups) + "." + frac_part
            had_thousands_sep = True
    elif has_comma:
        parts = body.split(",")
        if len(parts) > 2:
            # Banyak koma (mis. 1,200,000) -> pemisah ribuan
            if not parts[0] or not all(len(p) == 3 for p in parts[1:]):
                raise ValueError(f"Format pemisah ribuan salah pada '{num_str}'.")
            cleaned = "".join(parts)
            had_thousands_sep = True
        else:
            left, right = parts
            if not right:
                raise ValueError(f"Koma di akhir tanpa angka desimal pada '{num_str}'.")
            # Untuk satuan THOUSANDS, '250,000' atau '1,250' adalah pemisah ribuan;
            # untuk PERCENT/INDEX atau pecahan non-3-digit (mis. '0,3', '1,250%'),
            # koma tunggal adalah koma desimal Indonesia/Eropa.
            if (
                canonical_unit == UnitType.THOUSANDS
                and len(right) == 3
                and left != ""
                and left != "0"
                and len(left) <= 3
            ):
                cleaned = left + right
                had_thousands_sep = True
            else:
                cleaned = f"{left}.{right}"
    elif has_dot:
        parts = body.split(".")
        if len(parts) > 2:
            # Banyak titik (mis. 1.200.000) -> pemisah ribuan gaya Indonesia/Eropa
            if not parts[0] or not all(len(p) == 3 for p in parts[1:]):
                raise ValueError(f"Format pemisah titik salah pada '{num_str}'.")
            cleaned = "".join(parts)
            had_thousands_sep = True
        else:
            left, right = parts
            if not right:
                raise ValueError(f"Titik di akhir tanpa angka desimal pada '{num_str}'.")
            cleaned = body
    else:
        cleaned = body

    return f"{sign}{cleaned}", had_thousands_sep


def parse_economic_value(
    raw: str | int | float | Decimal | None,
    canonical_unit: UnitType,
) -> Optional[ParsedValue]:
    """Parse input ekonomi lintas-lokal menjadi Decimal presisi sesuai satuan kanonis.

    Mendukung:
      - Persentase: "0.3%", "-0.2%", "0,3%", "-0,2%", "0.0%"
      - Ribuan/Jutaan: "250K", "1.2M", "1,2M", "250,000" -> Decimal("250")
      - Indeks: "52.4", "52,4"
      - Kosong/tidak tersedia ("", None, "N/A", "--") -> mengembalikan None
      - Nilai nol ("0", "0.0", "0.0%", "-0.0%") -> ParsedValue(Decimal("0"), ...)
    """
    if raw is None:
        return None

    if isinstance(raw, bool):
        raise ValueError(f"Nilai boolean '{raw}' bukan angka ekonomi yang valid.")

    if isinstance(raw, Decimal):
        if raw.is_nan() or raw.is_infinite():
            raise ValueError(f"Nilai Decimal bukan angka berhingga: {raw}")
        clean_dec = Decimal("0") if raw == Decimal("0") else raw
        return _finalize_unit_normalization(
            value=clean_dec,
            unit=canonical_unit,
            raw_input=str(raw),
            suffix="",
            had_thousands_sep=False,
        )

    if isinstance(raw, int):
        return _finalize_unit_normalization(
            value=Decimal(raw),
            unit=canonical_unit,
            raw_input=str(raw),
            suffix="",
            had_thousands_sep=False,
        )

    if isinstance(raw, float):
        dec_from_float = Decimal(str(raw))
        if dec_from_float.is_nan() or dec_from_float.is_infinite():
            raise ValueError(f"Nilai float bukan angka berhingga: {raw}")
        clean_dec = Decimal("0") if dec_from_float == Decimal("0") else dec_from_float
        return _finalize_unit_normalization(
            value=clean_dec,
            unit=canonical_unit,
            raw_input=str(raw),
            suffix="",
            had_thousands_sep=False,
        )

    raw_str = str(raw).strip()
    if raw_str.lower() in _EMPTY_SENTINELS:
        return None

    # Normalisasi tanda minus unicode, hapus spasi internal dan simbol mata uang
    cleaned_raw = raw_str.translate(_UNICODE_MINUS_TABLE).strip()
    cleaned_raw = cleaned_raw.replace("$", "").replace("\u00a0", "").replace(" ", "")

    suffix = ""
    if cleaned_raw and cleaned_raw[-1].upper() in ("%", "K", "M", "B"):
        suffix = cleaned_raw[-1].upper()
        numeric_part = cleaned_raw[:-1]
    else:
        numeric_part = cleaned_raw

    decimal_str, had_thousands_sep = _normalize_numeric_string(
        numeric_part, canonical_unit=canonical_unit
    )
    try:
        parsed_dec = Decimal(decimal_str)
    except InvalidOperation as exc:
        raise ValueError(f"Gagal mem-parse nilai ekonomi '{raw_str}'.") from exc

    if parsed_dec == Decimal("0"):
        parsed_dec = Decimal("0")

    return _finalize_unit_normalization(
        value=parsed_dec,
        unit=canonical_unit,
        raw_input=raw_str,
        suffix=suffix,
        had_thousands_sep=had_thousands_sep,
    )


def _finalize_unit_normalization(
    *,
    value: Decimal,
    unit: UnitType,
    raw_input: str,
    suffix: str,
    had_thousands_sep: bool,
) -> ParsedValue:
    """Terapkan konversi satuan (K/M/B) dan normalisasi otomatis ribuan mentah."""
    note: Optional[str] = None

    if unit == UnitType.PERCENT:
        if suffix in ("K", "M", "B"):
            raise ValueError(
                f"Satuan tidak cocok: akhiran '{suffix}' pada '{raw_input}' tidak valid untuk indikator PERSEN (%)."
            )
        return ParsedValue(value=value, unit=unit, raw_input=raw_input, normalization_note=None)

    if unit == UnitType.INDEX:
        if suffix in ("%", "K", "M", "B"):
            raise ValueError(
                f"Satuan tidak cocok: akhiran '{suffix}' pada '{raw_input}' tidak valid untuk indikator INDEKS."
            )
        return ParsedValue(value=value, unit=unit, raw_input=raw_input, normalization_note=None)

    # UnitType.THOUSANDS
    if suffix == "%":
        raise ValueError(
            f"Satuan tidak cocok: akhiran '%' pada '{raw_input}' tidak valid untuk indikator RIBUAN (K)."
        )
    if suffix == "K":
        return ParsedValue(value=value, unit=unit, raw_input=raw_input, normalization_note=None)
    if suffix == "M":
        converted = value * Decimal("1000")
        note = (
            f"Konversi otomatis '{raw_input}' -> "
            f"{format_indicator_value(converted, unit)} (ribuan)."
        )
        return ParsedValue(value=converted, unit=unit, raw_input=raw_input, normalization_note=note)
    if suffix == "B":
        converted = value * Decimal("1000000")
        note = (
            f"Konversi otomatis '{raw_input}' -> "
            f"{format_indicator_value(converted, unit)} (ribuan)."
        )
        return ParsedValue(value=converted, unit=unit, raw_input=raw_input, normalization_note=note)

    # Tanpa akhiran untuk THOUSANDS: normalisasi angka mentah seperti "250,000" atau "250000"
    if (had_thousands_sep and abs(value) >= Decimal("1000")) or abs(value) >= Decimal("10000"):
        converted = value / Decimal("1000")
        note = (
            f"Normalisasi otomatis ribuan mentah '{raw_input}' -> "
            f"{format_indicator_value(converted, unit)}."
        )
        return ParsedValue(value=converted, unit=unit, raw_input=raw_input, normalization_note=note)

    return ParsedValue(value=value, unit=unit, raw_input=raw_input, normalization_note=note)


def check_plausibility(indicator_key: str, value: Decimal) -> PlausibilityResult:
    """Periksa apakah nilai hasil parsing berada di dalam rentang wajar indikator."""
    if indicator_key not in INDICATORS:
        raise KeyError(f"Indikator tidak dikenal: '{indicator_key}'")
    spec = INDICATORS[indicator_key]
    is_plausible = spec.plausible_min <= value <= spec.plausible_max
    if is_plausible:
        return PlausibilityResult(
            is_plausible=True,
            value=value,
            min_bound=spec.plausible_min,
            max_bound=spec.plausible_max,
            message=None,
        )
    return PlausibilityResult(
        is_plausible=False,
        value=value,
        min_bound=spec.plausible_min,
        max_bound=spec.plausible_max,
        message=(
            f"PENGAMAN INPUT: Nilai {spec.display_name} "
            f"{format_indicator_value(value, spec.canonical_unit)} di luar batas wajar "
            f"[{format_indicator_value(spec.plausible_min, spec.canonical_unit)}, "
            f"{format_indicator_value(spec.plausible_max, spec.canonical_unit)}]."
        ),
    )


# ==============================================================================
# Utilitas Zona Waktu & DST Lintas-OS (America/New_York <-> Asia/Jakarta)
# ==============================================================================
def now_utc() -> datetime:
    """Kembalikan waktu UTC saat ini (timezone-aware)."""
    return datetime.now(TZ_UTC)


def to_et(dt: datetime) -> datetime:
    """Konversi datetime apa pun (naive dianggap UTC) ke America/New_York (EST/EDT)."""
    aware = dt.replace(tzinfo=TZ_UTC) if dt.tzinfo is None else dt
    return aware.astimezone(TZ_ET)


def to_wib(dt: datetime) -> datetime:
    """Konversi datetime apa pun (naive dianggap UTC) ke Asia/Jakarta (WIB, UTC+7)."""
    aware = dt.replace(tzinfo=TZ_UTC) if dt.tzinfo is None else dt
    return aware.astimezone(TZ_WIB)


def et_to_wib(dt_et: datetime) -> datetime:
    """Konversi datetime America/New_York (naive dianggap ET) ke Asia/Jakarta (WIB)."""
    localized = dt_et.replace(tzinfo=TZ_ET) if dt_et.tzinfo is None else dt_et.astimezone(TZ_ET)
    return localized.astimezone(TZ_WIB)


def format_et(dt: datetime) -> str:
    """Format datetime sebagai 'YYYY-MM-DD HH:MM:SS EST/EDT'."""
    converted = to_et(dt)
    return converted.strftime("%Y-%m-%d %H:%M:%S %Z")


def format_wib(dt: datetime) -> str:
    """Format datetime sebagai 'YYYY-MM-DD HH:MM:SS WIB'."""
    converted = to_wib(dt)
    return converted.strftime("%Y-%m-%d %H:%M:%S %Z")


def parse_iso_timestamp(raw_iso: str) -> datetime:
    """Parse string timestamp ISO-8601 menjadi datetime UTC timezone-aware."""
    cleaned = raw_iso.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=TZ_UTC)
    return parsed.astimezone(TZ_UTC)


# ==============================================================================
# Sensor Rahasia (Secret Hygiene) & JSON Atomik
# ==============================================================================
def sanitize_secrets(text: str, secrets: Optional[Sequence[str]] = None) -> str:
    """Hapus token bot Telegram, API key, dan parameter rahasia dari teks log/error."""
    if not text:
        return ""

    sanitized = str(text)

    if secrets:
        for secret in secrets:
            if secret and len(secret.strip()) >= 4:
                sanitized = sanitized.replace(secret.strip(), "[REDACTED]")

    for env_key in (
        "TELEGRAM_BOT_TOKEN",
        "FINNHUB_API_KEY",
        "TRADINGECONOMICS_API_KEY",
        "APP_ACCESS_PIN",
        "CRON_SECRET",
    ):
        env_val = os.getenv(env_key, "").strip()
        if env_val and len(env_val) >= 4:
            sanitized = sanitized.replace(env_val, "[REDACTED]")

    sanitized = _TELEGRAM_BOT_RE.sub("bot[REDACTED]", sanitized)
    sanitized = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", sanitized)
    return sanitized


def atomic_write_json(path: Path, payload: Any) -> None:
    """Tulis file JSON secara atomik memakai file sementara di folder yang sama + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()
        raise


def safe_read_json(path: Path, default: Any = None) -> Any:
    """Baca JSON dari disk secara aman; kembalikan default bila file tidak ada/rusak."""
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def serialize_decimal(value: Optional[Decimal], places: Optional[int] = None) -> Optional[str]:
    """Serialisasi Decimal secara bersih menjadi string untuk penyimpanan JSON/CSV."""
    if value is None:
        return None
    if places is not None:
        return str(quantize_decimal(value, places=places))
    clean_val = Decimal("0") if value == Decimal("0") else value
    return str(clean_val)
