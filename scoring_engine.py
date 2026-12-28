"""Mesin skor kuantitatif Decimal presisi: Z-score, revisi aditif, filter konflik, dan regime."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Mapping, Optional, Sequence

from config import (
    CROSS_BUNDLE_CONFLICT_Z,
    DEFENSIVE_REGIMES,
    INDICATORS,
    MACRO_MULTIPLIER_DEFAULT,
    MAGNITUDE_EXTREME_MIN,
    MAGNITUDE_MODERATE_MIN,
    MAGNITUDE_STRONG_MIN,
    MAJOR_CONFLICT_Z,
    MAJOR_WEIGHT_THRESHOLD,
    MINOR_DIVERGENCE_Z,
    MINOR_EXTREME_CONFLICT_Z,
    REGIME_RULES,
    REVISION_WARNING_Z,
    Z_SCORE_CAP,
    resolve_bundle,
    validate_macro_multiplier,
)
from models import (
    CrossBundleEvaluation,
    CrossBundleStatus,
    IndicatorReading,
    MagnitudeTier,
    MarketRegime,
    ReleaseBundleSpec,
    RunMode,
    ScoredComponent,
    ScoringResult,
    SignalBias,
)
from utils import (
    format_et,
    format_signed_decimal,
    format_wib,
    now_utc,
    quantize_decimal,
)


class ScoringValidationError(ValueError):
    """Error validasi saat input rilis tidak memenuhi invarian kuantitatif."""


def _clip_decimal(value: Decimal, lower: Decimal, upper: Decimal) -> Decimal:
    """Batasi Decimal secara ketat di dalam [lower, upper]."""
    if value < lower:
        return lower
    if value > upper:
        return upper
    return value


def _classify_magnitude(abs_final_score: Decimal, signal_bias: SignalBias) -> MagnitudeTier:
    """Ikat kekuatan kejutan ke status sinyal & ambang regime aktif.

    - TIDAK ENTRY (zona netral) -> selalu TIDAK SIGNIFIKAN.
    - Sinyal VALID (BULLISH / BEARISH) -> tidak pernah TIDAK SIGNIFIKAN;
      < 1.25 -> SEDANG (termasuk 0.45-0.49 pada HAWKISH_FED / DOVISH_FED),
      1.25 s/d < 2.00 -> KUAT, >= 2.00 -> EKSTREM.
    """
    if signal_bias == SignalBias.NO_TRADE:
        return MagnitudeTier.INSIGNIFICANT

    if signal_bias in (SignalBias.BULLISH, SignalBias.BEARISH):
        if abs_final_score < MAGNITUDE_STRONG_MIN:
            return MagnitudeTier.MODERATE
        if abs_final_score < MAGNITUDE_EXTREME_MIN:
            return MagnitudeTier.STRONG
        return MagnitudeTier.EXTREME

    # Untuk status KONFLIK, laporkan skala besaran absolut secara informatif
    if abs_final_score < MAGNITUDE_MODERATE_MIN:
        return MagnitudeTier.INSIGNIFICANT
    if abs_final_score < MAGNITUDE_STRONG_MIN:
        return MagnitudeTier.MODERATE
    if abs_final_score < MAGNITUDE_EXTREME_MIN:
        return MagnitudeTier.STRONG
    return MagnitudeTier.EXTREME


def _has_opposite_signs(lhs: Decimal, rhs: Decimal) -> bool:
    """Kembalikan True hanya jika dua Decimal non-nol memiliki tanda berlawanan."""
    return (lhs > Decimal("0") and rhs < Decimal("0")) or (
        lhs < Decimal("0") and rhs > Decimal("0")
    )


def _normalize_active_weights(
    bundle: ReleaseBundleSpec,
    active_keys: Sequence[str],
) -> dict[str, Decimal]:
    """Normalisasi ulang bobot indikator aktif agar totalnya persis Decimal('1')."""
    total_raw_weight = sum((bundle.weights[k] for k in active_keys), Decimal("0"))
    if total_raw_weight <= Decimal("0"):
        raise ScoringValidationError(
            f"Total bobot aktif paket '{bundle.key}' harus bernilai positif."
        )

    normalized: dict[str, Decimal] = {
        k: bundle.weights[k] / total_raw_weight for k in active_keys
    }

    # Koreksi drift desimal berulang pada komponen berbobot terbesar agar total persis 1
    residual = Decimal("1") - sum(normalized.values(), Decimal("0"))
    if residual != Decimal("0"):
        anchor_key = max(active_keys, key=lambda k: bundle.weights[k])
        normalized[anchor_key] = normalized[anchor_key] + residual

    return normalized


def _index_readings(
    readings: Mapping[str, IndicatorReading] | Sequence[IndicatorReading],
) -> dict[str, IndicatorReading]:
    """Normalisasi input bacaan indikator menjadi kamus terindeks huruf kapital."""
    indexed: dict[str, IndicatorReading] = {}
    if isinstance(readings, Mapping):
        for raw_key, reading in readings.items():
            key = raw_key.strip().upper()
            if key in indexed:
                raise ScoringValidationError(f"Kunci indikator duplikat terdeteksi: '{key}'.")
            indexed[key] = reading
        return indexed

    for item in readings:
        key = item.indicator_key.strip().upper()
        if key in indexed:
            raise ScoringValidationError(f"Indikator duplikat terdeteksi: '{key}'.")
        indexed[key] = item
    return indexed


def evaluate_release(
    bundle_or_key: str | ReleaseBundleSpec,
    readings: Mapping[str, IndicatorReading] | Sequence[IndicatorReading],
    *,
    market_regime: MarketRegime = MarketRegime.NORMAL,
    macro_multiplier: Decimal = MACRO_MULTIPLIER_DEFAULT,
    force_multiplier: bool = False,
    run_mode: RunMode = RunMode.MANUAL_CLI,
    timestamp_utc: Optional[datetime] = None,
    extra_warnings: Sequence[str] = (),
) -> ScoringResult:
    """Evaluasi paket rilis ekonomi AS menggunakan aritmatika Decimal presisi.

    Konvensi Tanda (Hawkishness):
      - Positif (+): Hawkish USD / Bearish XAUUSD (bias SELL)
      - Negatif (-): Dovish USD / Bullish XAUUSD (bias BUY)
    """
    bundle = (
        bundle_or_key
        if isinstance(bundle_or_key, ReleaseBundleSpec)
        else resolve_bundle(bundle_or_key)
    )

    if market_regime not in REGIME_RULES:
        raise ScoringValidationError(f"Regime pasar tidak didukung: {market_regime}")

    try:
        validated_multiplier, _ = validate_macro_multiplier(macro_multiplier, clamp=False)
    except ValueError as exc:
        raise ScoringValidationError(str(exc)) from exc

    warnings_list: list[str] = list(extra_warnings)

    # Guardrail Double-Counting: Regime Defensif (GEOPOLITICAL_RISK / THIN_LIQUIDITY) vs M > 1.00
    effective_multiplier = validated_multiplier
    if market_regime in DEFENSIVE_REGIMES and validated_multiplier > Decimal("1.00"):
        if not force_multiplier:
            effective_multiplier = Decimal("1.00")
            warnings_list.append(
                f"PERINGATAN PENGALI DEFENSIF: Pengali Makro {quantize_decimal(validated_multiplier, 2)}x "
                f"dibatasi otomatis ke 1.00x pada regime {market_regime.value} agar tidak melemahkan "
                f"proteksi ambang batas regime (gunakan --force-multiplier untuk memaksa)."
            )
        else:
            warnings_list.append(
                f"PERINGATAN PENGALI DEFENSIF: Pengali Makro {quantize_decimal(validated_multiplier, 2)}x "
                f"dipaksakan (--force-multiplier) pada regime {market_regime.value} — "
                f"memperlemah proteksi ambang batas defensif!"
            )

    reading_map = _index_readings(readings)
    unknown_keys = [k for k in reading_map if k not in bundle.weights]
    if unknown_keys:
        raise ScoringValidationError(
            f"Input memuat indikator yang bukan bagian dari paket '{bundle.key}': "
            f"{', '.join(sorted(unknown_keys))}"
        )

    # Filter ketat `is not None` — angka 0.0 adalah data rilis yang sah!
    active_keys: list[str] = []
    for ind_key in bundle.weights:
        reading = reading_map.get(ind_key)
        if reading is not None and reading.actual is not None and reading.forecast is not None:
            active_keys.append(ind_key)

    if not active_keys:
        raise ScoringValidationError(
            f"Tidak dapat menghitung paket '{bundle.display_name}': minimal 1 indikator utama "
            f"wajib memiliki nilai Aktual dan Forecast."
        )

    normalized_weights = _normalize_active_weights(bundle, active_keys)

    conflict_reasons: list[str] = []
    normalization_notes: list[str] = []
    scored_components: list[ScoredComponent] = []
    active_scored: list[ScoredComponent] = []

    # 1. Z-score komponen disesuaikan polaritas (Decimal presisi)
    for ind_key, raw_weight in bundle.weights.items():
        spec = INDICATORS[ind_key]
        reading = reading_map.get(ind_key)
        if reading is not None and reading.normalization_notes:
            normalization_notes.extend(reading.normalization_notes)

        is_active = (
            ind_key in normalized_weights
            and reading is not None
            and reading.actual is not None
            and reading.forecast is not None
        )
        if is_active and reading is not None and reading.actual is not None and reading.forecast is not None:
            raw_z = (
                Decimal(spec.polarity)
                * (reading.actual - reading.forecast)
                / spec.historical_std_dev
            )
            was_capped = abs(raw_z) > Z_SCORE_CAP
            z_score = _clip_decimal(raw_z, -Z_SCORE_CAP, Z_SCORE_CAP)
            if was_capped:
                warnings_list.append(
                    f"PERINGATAN: ANOMALI Z-SCORE DIBATASI ±5.00 (VERIFIKASI DATA) "
                    f"[{spec.display_name}: Z mentah={format_signed_decimal(raw_z)}]"
                )
            component = ScoredComponent(
                indicator_key=ind_key,
                display_name=spec.display_name,
                unit=spec.canonical_unit,
                polarity=spec.polarity,
                historical_std_dev=spec.historical_std_dev,
                actual=reading.actual,
                forecast=reading.forecast,
                old_previous=reading.old_previous,
                revised_previous=reading.revised_previous,
                raw_weight=raw_weight,
                normalized_weight=normalized_weights[ind_key],
                unclipped_z_score=raw_z,
                z_score=z_score,
                was_capped=was_capped,
                is_active=True,
            )
            active_scored.append(component)
        else:
            component = ScoredComponent(
                indicator_key=ind_key,
                display_name=spec.display_name,
                unit=spec.canonical_unit,
                polarity=spec.polarity,
                historical_std_dev=spec.historical_std_dev,
                actual=reading.actual if reading is not None else None,
                forecast=reading.forecast if reading is not None else None,
                old_previous=reading.old_previous if reading is not None else None,
                revised_previous=reading.revised_previous if reading is not None else None,
                raw_weight=raw_weight,
                normalized_weight=Decimal("0"),
                unclipped_z_score=None,
                z_score=None,
                was_capped=False,
                is_active=False,
            )
        scored_components.append(component)

    # 2. Komposit Primer (Tanpa Dilusi)
    primary_composite = sum(
        (comp.normalized_weight * comp.z_score for comp in active_scored if comp.z_score is not None),
        Decimal("0"),
    )

    # 3. Pengubah Revisi Aditif berbasis sensitivitas paket (NFP/Retail Sales: 0.25 clip ±1.00; lainnya: 0.15 clip ±0.75)
    rev_key = bundle.primary_revision_indicator
    rev_spec = INDICATORS[rev_key]
    rev_reading = reading_map.get(rev_key)
    revision_z_score: Optional[Decimal] = None
    revision_contribution: Decimal = Decimal("0.00")
    revision_was_capped: bool = False

    if (
        rev_reading is not None
        and rev_reading.old_previous is not None
        and rev_reading.revised_previous is not None
    ):
        if rev_reading.revised_previous == rev_reading.old_previous:
            revision_z_score = Decimal("0.00")
            revision_contribution = Decimal("0.00")
        else:
            raw_z_rev = (
                Decimal(rev_spec.polarity)
                * (rev_reading.revised_previous - rev_reading.old_previous)
                / rev_spec.historical_std_dev
            )
            revision_was_capped = abs(raw_z_rev) > Z_SCORE_CAP
            revision_z_score = _clip_decimal(raw_z_rev, -Z_SCORE_CAP, Z_SCORE_CAP)
            if revision_was_capped:
                warnings_list.append(
                    f"PERINGATAN: ANOMALI Z-SCORE DIBATASI ±5.00 (VERIFIKASI DATA) "
                    f"[REVISI {rev_spec.display_name}: Z mentah={format_signed_decimal(raw_z_rev)}]"
                )
            revision_contribution = _clip_decimal(
                bundle.revision_weight * revision_z_score,
                -bundle.revision_contribution_cap,
                bundle.revision_contribution_cap,
            )

    raw_composite = primary_composite + revision_contribution
    final_composite = raw_composite * effective_multiplier

    # 4. Filter Konflik & Divergensi (Dievaluasi SEBELUM Pengali Makro)
    has_hard_conflict = False

    # 4a. Konflik Keras 1: Komponen Utama vs Utama (bobot >= 0.20, tanda berlawanan, |Z| >= 0.50)
    major_components = [
        comp
        for comp in active_scored
        if comp.normalized_weight >= MAJOR_WEIGHT_THRESHOLD and comp.z_score is not None
    ]
    for idx_a in range(len(major_components)):
        comp_a = major_components[idx_a]
        if comp_a.z_score is None:
            continue
        for idx_b in range(idx_a + 1, len(major_components)):
            comp_b = major_components[idx_b]
            if comp_b.z_score is None:
                continue
            if (
                _has_opposite_signs(comp_a.z_score, comp_b.z_score)
                and abs(comp_a.z_score) >= MAJOR_CONFLICT_Z
                and abs(comp_b.z_score) >= MAJOR_CONFLICT_Z
            ):
                has_hard_conflict = True
                conflict_reasons.append(
                    f"KONFLIK KOMPONEN UTAMA: {comp_a.display_name} "
                    f"(Z={format_signed_decimal(comp_a.z_score)}, bobot={quantize_decimal(comp_a.normalized_weight, 2)}) "
                    f"berlawanan dengan {comp_b.display_name} "
                    f"(Z={format_signed_decimal(comp_b.z_score)}, bobot={quantize_decimal(comp_b.normalized_weight, 2)})"
                )

    # 4b. Konflik Keras 2: Komponen Minor Ekstrem (|Z| >= 1.50) & Divergensi Lunak (0.75 <= |Z| < 1.50)
    minor_components = [
        comp
        for comp in active_scored
        if comp.normalized_weight < MAJOR_WEIGHT_THRESHOLD and comp.z_score is not None
    ]
    if primary_composite != Decimal("0"):
        for minor in minor_components:
            if minor.z_score is None:
                continue
            if _has_opposite_signs(minor.z_score, primary_composite):
                abs_minor_z = abs(minor.z_score)
                if abs_minor_z >= MINOR_EXTREME_CONFLICT_Z:
                    has_hard_conflict = True
                    conflict_reasons.append(
                        f"KONFLIK EKSTREM KOMPONEN MINOR: {minor.display_name} "
                        f"(Z={format_signed_decimal(minor.z_score)}, bobot={quantize_decimal(minor.normalized_weight, 2)}) "
                        f"sangat berlawanan dengan Komposit Primer ({format_signed_decimal(primary_composite)})"
                    )
                elif abs_minor_z >= MINOR_DIVERGENCE_Z:
                    warnings_list.append(
                        f"PERINGATAN: DIVERGENSI KOMPONEN MINOR "
                        f"({minor.display_name}: Z={format_signed_decimal(minor.z_score)}, "
                        f"bobot={quantize_decimal(minor.normalized_weight, 2)})"
                    )

    # 4c. Konflik Keras 3 (Revisi Ekstrem Paket Sensitif) & Peringatan Revisi Berlawanan (Non-Blokir)
    if (
        revision_z_score is not None
        and primary_composite != Decimal("0")
        and _has_opposite_signs(revision_z_score, primary_composite)
    ):
        abs_rev_z = abs(revision_z_score)
        if (
            bundle.revision_hard_conflict_z is not None
            and abs_rev_z >= bundle.revision_hard_conflict_z
        ):
            has_hard_conflict = True
            conflict_reasons.append(
                f"KONFLIK REVISI EKSTREM: Revisi {rev_spec.display_name} "
                f"(Z_rev={format_signed_decimal(revision_z_score)}, efek={format_signed_decimal(revision_contribution)}) "
                f"sangat berlawanan dengan Komposit Primer ({format_signed_decimal(primary_composite)})"
            )
        elif abs_rev_z >= REVISION_WARNING_Z:
            warnings_list.append(
                f"PERINGATAN: REVISI BESAR BERLAWANAN ARAH "
                f"({rev_spec.display_name}: Z_rev={format_signed_decimal(revision_z_score)}, "
                f"efek={format_signed_decimal(revision_contribution)})"
            )

    # 5. Klasifikasi Sinyal Berbasis Regime & Kekuatan Kejutan (Terkait Status Sinyal)
    regime_rule = REGIME_RULES[market_regime]
    if has_hard_conflict:
        signal_bias = SignalBias.CONFLICT
    elif final_composite >= regime_rule.bearish_threshold:
        signal_bias = SignalBias.BEARISH
    elif final_composite <= -regime_rule.bullish_threshold:
        signal_bias = SignalBias.BULLISH
    else:
        signal_bias = SignalBias.NO_TRADE

    magnitude = _classify_magnitude(abs(final_composite), signal_bias)

    ts_utc = timestamp_utc if timestamp_utc is not None else now_utc()
    return ScoringResult(
        bundle_key=bundle.key,
        bundle_name=bundle.display_name,
        run_mode=run_mode,
        market_regime=market_regime,
        regime_rule=regime_rule,
        macro_multiplier=effective_multiplier,
        timestamp_utc=ts_utc,
        timestamp_et=format_et(ts_utc),
        timestamp_wib=format_wib(ts_utc),
        components=tuple(scored_components),
        revision_indicator=rev_key,
        revision_z_score=revision_z_score,
        revision_was_capped=revision_was_capped,
        primary_composite=primary_composite,
        revision_contribution=revision_contribution,
        raw_composite=raw_composite,
        final_composite=final_composite,
        magnitude=magnitude,
        signal_bias=signal_bias,
        has_hard_conflict=has_hard_conflict,
        conflict_reasons=tuple(conflict_reasons),
        warnings=tuple(warnings_list),
        normalization_notes=tuple(normalization_notes),
    )


def evaluate_cross_bundle_conflict(
    results: Sequence[ScoringResult],
    *,
    conflict_threshold: Decimal = CROSS_BUNDLE_CONFLICT_Z,
) -> CrossBundleEvaluation:
    """Evaluasi konflik lintas-paket untuk rilis [SERENTAK] pada timestamp yang sama.

    Jika 2+ paket memiliki Final_Composite berlawanan tanda dan masing-masing
    |Final_Composite| >= 0.50, status gabungan menjadi KONFLIK LINTAS-PAKET (TUNGGU 15 MENIT).
    """
    ordered = tuple(results)
    conflict_notes: list[str] = []
    has_cross_conflict = False

    for idx_a in range(len(ordered)):
        res_a = ordered[idx_a]
        for idx_b in range(idx_a + 1, len(ordered)):
            res_b = ordered[idx_b]
            if (
                _has_opposite_signs(res_a.final_composite, res_b.final_composite)
                and abs(res_a.final_composite) >= conflict_threshold
                and abs(res_b.final_composite) >= conflict_threshold
            ):
                has_cross_conflict = True
                conflict_notes.append(
                    f"KONFLIK LINTAS-PAKET (TUNGGU 15 MENIT): {res_a.bundle_name} "
                    f"(Skor {format_signed_decimal(res_a.final_composite)}) berlawanan arah dengan "
                    f"{res_b.bundle_name} (Skor {format_signed_decimal(res_b.final_composite)})."
                )

    if has_cross_conflict:
        return CrossBundleEvaluation(
            results=ordered,
            has_cross_conflict=True,
            status=CrossBundleStatus.CROSS_CONFLICT,
            conflict_summary=conflict_notes[0],
            warnings=tuple(conflict_notes),
        )

    valid_dirs = {
        r.signal_bias
        for r in ordered
        if r.signal_bias in (SignalBias.BULLISH, SignalBias.BEARISH)
    }
    if any(r.signal_bias == SignalBias.CONFLICT for r in ordered):
        return CrossBundleEvaluation(
            results=ordered,
            has_cross_conflict=False,
            status=CrossBundleStatus.CROSS_CONFLICT,
            conflict_summary="Salah satu paket serentak mengalami konflik internal — tunggu 15 menit.",
            warnings=("Salah satu paket dalam rilis serentak mengalami KONFLIK internal.",),
        )
    if len(valid_dirs) == 1:
        valid_count = sum(
            1 for r in ordered if r.signal_bias in (SignalBias.BULLISH, SignalBias.BEARISH)
        )
        status = (
            CrossBundleStatus.ALIGNED
            if valid_count >= 2
            else CrossBundleStatus.SINGLE_DOMINANT
        )
        return CrossBundleEvaluation(
            results=ordered,
            has_cross_conflict=False,
            status=status,
            conflict_summary=None,
            warnings=(),
        )

    return CrossBundleEvaluation(
        results=ordered,
        has_cross_conflict=False,
        status=CrossBundleStatus.NEUTRAL,
        conflict_summary=None,
        warnings=(),
    )


# Alias kompatibilitas untuk evaluasi paket serentak lintas-modul/API
evaluate_simultaneous_bundles = evaluate_cross_bundle_conflict
