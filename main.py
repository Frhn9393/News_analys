"""Antarmuka CLI & Menu Interaktif Bahasa Indonesia untuk Sistem Analisis Berita XAUUSD."""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Optional

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from config import (
    BUNDLE_SHORT_LABELS,
    DEFENSIVE_REGIMES,
    INDICATORS,
    NON_USD_RADAR_CURRENCIES,
    REGIME_RULES,
    RELEASE_BUNDLES,
    load_settings,
    make_single_release_bundle,
    resolve_bundle,
    validate_macro_multiplier,
)
from data_fetcher import (
    ProcessedEventStore,
    ProviderFallbackError,
    create_provider,
    extract_prefill_for_bundle,
    fetch_enriched_schedule,
    fetch_non_usd_radar,
    find_concurrent_bundles_at_timestamp,
    poll_for_bundle_release,
)
from logger import JournalLogger
from models import (
    AppSettings,
    CalendarProviderType,
    EventCategory,
    IndicatorReading,
    MarketRegime,
    NonUsdRadarResult,
    ReleaseBundleSpec,
    RunMode,
    ScheduleFetchResult,
    ScoringResult,
)
from notifier import (
    TelegramNotifier,
    render_cross_bundle_summary,
    render_terminal_dashboard,
)
from scoring_engine import (
    ScoringValidationError,
    evaluate_cross_bundle_conflict,
    evaluate_release,
)
from utils import (
    check_plausibility,
    format_et,
    format_indicator_value,
    format_wib,
    now_utc,
    parse_economic_value,
    sanitize_secrets,
    to_et,
    to_wib,
)

MENU_BUNDLE_KEYS: tuple[str, ...] = (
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

_BULAN_ID: dict[int, str] = {
    1: "Jan",
    2: "Feb",
    3: "Mar",
    4: "Apr",
    5: "Mei",
    6: "Jun",
    7: "Jul",
    8: "Agu",
    9: "Sep",
    10: "Okt",
    11: "Nov",
    12: "Des",
}


class UserCancelledInput(Exception):
    """Dilempar saat pengguna membatalkan input atau menutup stream (Ctrl+C / EOF)."""


def _safe_input(prompt: str) -> str:
    """Wrapper input() aman terhadap EOFError (piped stdin habis / Ctrl+D)."""
    try:
        return input(prompt).strip()
    except EOFError as exc:
        raise UserCancelledInput("Input dihentikan.") from exc


def _format_compact_wib(dt_utc: datetime) -> str:
    """Format waktu WIB ringkas ramah baca, mis. '28 Des 20:30'."""
    dt_wib = to_wib(dt_utc)
    return f"{dt_wib.day:02d} {_BULAN_ID[dt_wib.month]} {dt_wib.strftime('%H:%M')}"


def _format_compact_et(dt_utc: datetime) -> str:
    """Format waktu ET ringkas, mis. '08:30 EST'."""
    dt_et = to_et(dt_utc)
    return dt_et.strftime("%H:%M %Z")


def _xau_impact_style(category: EventCategory, xau_label: str) -> tuple[str, str]:
    """Kembalikan (label_tampilan, gaya_rich) sesuai klasifikasi relevansi XAUUSD."""
    if category == EventCategory.QUALITATIVE_HIGH:
        return xau_label, "bold magenta"
    if category == EventCategory.NUMERIC_BUNDLE:
        return xau_label, "bold red"
    if category == EventCategory.BANK_HOLIDAY:
        return xau_label, "bold yellow"
    if category == EventCategory.SECONDARY_MACRO:
        return xau_label, "yellow"
    return xau_label, "dim"


def _render_schedule(
    schedule: ScheduleFetchResult,
    console: Console,
    *,
    show_all: bool = False,
) -> None:
    """Tampilkan jadwal berita USD terfilter relevansi XAUUSD + banner Bank Holiday."""
    for warn in schedule.warnings:
        console.print(f"[bold yellow]! {warn}[/bold yellow]")

    if schedule.suggest_thin_liquidity and schedule.thin_liquidity_alert:
        console.print(
            Panel(
                schedule.thin_liquidity_alert,
                title="Peringatan Likuiditas Tipis — Disarankan Regime THIN_LIQUIDITY",
                border_style="bold yellow",
                box=box.HEAVY,
            )
        )

    cache_state = "LIVE"
    if schedule.from_cache:
        cache_state = "CACHE LAMA" if schedule.is_stale_cache else "CACHE"

    visible_events = [
        evt
        for evt in schedule.events
        if show_all or evt.category != EventCategory.IGNORED
    ]
    hidden_count = len(schedule.events) - len(visible_events)

    if not visible_events:
        console.print(
            Panel(
                "Tidak ada jadwal berita USD relevan XAUUSD yang ditemukan pada periode ini.",
                title=f"Jadwal Berita Ekonomi USD ({schedule.provider.upper()} | {cache_state})",
                border_style="yellow",
            )
        )
        if hidden_count > 0:
            console.print(
                f"[dim]{hidden_count} event non-XAUUSD (minyak/gas/energi) disembunyikan. "
                f"Gunakan flag --all untuk melihat semua.[/dim]"
            )
        return

    table = Table(
        title=f"Jadwal Berita Ekonomi USD — Filter XAUUSD ({schedule.provider.upper()} | {cache_state})",
        box=box.SIMPLE_HEAVY,
        expand=True,
        pad_edge=False,
        padding=(0, 1),
        show_lines=True,
    )
    table.add_column("Waktu (WIB / ET)", style="bold cyan", no_wrap=True)
    table.add_column("Berita USD", style="bold white", min_width=18, ratio=3)
    table.add_column("Dampak XAU", justify="center", max_width=12)
    table.add_column("Aktual", justify="right", no_wrap=True)
    table.add_column("Fcst / Prev", justify="right")
    table.add_column("Paket", style="magenta", no_wrap=True)

    has_qualitative = False
    for group in schedule.groups:
        for evt in group.events:
            if not show_all and evt.category == EventCategory.IGNORED:
                continue
            if evt.category == EventCategory.QUALITATIVE_HIGH:
                has_qualitative = True

            short_pkg = BUNDLE_SHORT_LABELS.get(evt.bundle_key or "", "-")
            title_display = evt.title
            if group.is_concurrent_high_impact and evt.category in (
                EventCategory.NUMERIC_BUNDLE,
                EventCategory.QUALITATIVE_HIGH,
            ):
                title_display = f"{evt.title} [bold yellow][SERENTAK][/bold yellow]"

            imp_label, imp_style = _xau_impact_style(evt.category, evt.xau_impact_label)
            fcst_disp = evt.forecast_raw or "-"
            prev_disp = evt.previous_raw or "-"
            fcst_prev = f"{fcst_disp} / {prev_disp}"
            if evt.category == EventCategory.BANK_HOLIDAY:
                waktu_cell = "Sepanjang Hari\n[dim cyan](All Day)[/dim cyan]"
            else:
                waktu_cell = (
                    f"{_format_compact_wib(evt.timestamp_utc)} WIB\n"
                    f"[dim cyan]{_format_compact_et(evt.timestamp_utc)}[/dim cyan]"
                )

            table.add_row(
                waktu_cell,
                title_display,
                f"[{imp_style}]{imp_label}[/{imp_style}]",
                evt.actual_raw or "-",
                fcst_prev,
                short_pkg,
            )

    console.print(table)

    if hidden_count > 0:
        console.print(
            f"[dim]* {hidden_count} event kebisingan non-XAUUSD (Crude Oil / Gas / energi) disembunyikan. "
            f"Gunakan --all untuk menampilkan semua.[/dim]"
        )
    if has_qualitative:
        console.print(
            "[magenta]* Event Kualitatif (FOMC/FED) tidak dihitung dengan Z-Score numerik — "
            "perlakukan sebagai event-risk volatilitas tinggi.[/magenta]"
        )

    concurrent_groups = [g for g in schedule.groups if g.is_concurrent_high_impact]
    if concurrent_groups:
        alert_lines = [
            f"! {g.concurrency_warning}"
            for g in concurrent_groups
            if g.concurrency_warning is not None
        ]
        console.print(
            Panel(
                "\n".join(alert_lines),
                title="Peringatan Rilis Serentak",
                border_style="yellow",
                box=box.ROUNDED,
            )
        )


def _render_non_usd_radar(
    radar: NonUsdRadarResult,
    console: Console,
    *,
    currency: str = "ALL",
    include_medium: bool = False,
) -> None:
    """Tampilkan Radar Berita Non-USD (read-only volatility awareness, tanpa Z-Score)."""
    for warn in radar.warnings:
        console.print(f"[bold yellow]! {warn}[/bold yellow]")

    cache_state = "LIVE"
    if radar.from_cache:
        cache_state = "CACHE LAMA" if radar.is_stale_cache else "CACHE"

    curr_label = "SEMUA (EUR/GBP/JPY/CNY/AUD/CAD/CHF)" if currency.upper() == "ALL" else currency.upper()
    imp_label = "TINGGI + SEDANG" if include_medium else "TINGGI"

    console.print(
        Panel(
            "Mode Pemantauan Volatilitas (Read-Only) — Tidak masuk mesin Z-Score.\n"
            f"[dim]Filter Mata Uang: {curr_label}  |  Dampak: {imp_label}  |  "
            f"Sumber: {radar.provider.upper()} ({cache_state})[/dim]",
            title="Radar Berita Non-USD (Kesadaran Volatilitas Lintas-Pair)",
            border_style="cyan",
            box=box.ROUNDED,
        )
    )

    if not radar.events:
        console.print(
            "[yellow]Tidak ada jadwal berita Non-USD yang cocok dengan filter saat ini.[/yellow]"
        )
        return

    table = Table(
        title=f"Radar Berita Non-USD ({radar.provider.upper()} | {cache_state})",
        box=box.SIMPLE_HEAVY,
        expand=True,
        pad_edge=False,
        padding=(0, 1),
        show_lines=True,
    )
    table.add_column("Waktu (WIB / ET)", style="bold cyan", no_wrap=True)
    table.add_column("Uang", justify="center", style="bold magenta", no_wrap=True)
    table.add_column("Berita Non-USD", style="bold white", ratio=2)
    table.add_column("Dampak", justify="center", no_wrap=True)
    table.add_column("Pair Terdampak", style="cyan", ratio=2)
    table.add_column("Efek ke XAUUSD", style="dim white", ratio=2)

    for evt in radar.events:
        imp_style = "bold red" if evt.impact_label_id == "TINGGI" else "yellow"
        waktu_cell = (
            f"{_format_compact_wib(evt.timestamp_utc)} WIB\n"
            f"[dim cyan]{_format_compact_et(evt.timestamp_utc)}[/dim cyan]"
        )
        table.add_row(
            waktu_cell,
            evt.currency,
            evt.title,
            f"[{imp_style}]{evt.impact_label_id}[/{imp_style}]",
            ", ".join(evt.affected_pairs),
            evt.xauusd_indirect_effect,
        )

    console.print(table)


def _prompt_value_with_guardrail(
    prompt_label: str,
    indicator_key: str,
    *,
    console: Console,
    default_value: Optional[Decimal] = None,
    allow_skip: bool = False,
) -> tuple[Optional[Decimal], Optional[str]]:
    """Minta satu angka input ekonomi dengan parser lintas-lokal & pengaman typo."""
    spec = INDICATORS[indicator_key]
    default_hint = ""
    if default_value is not None:
        default_hint = f" [Enter = {format_indicator_value(default_value, spec.canonical_unit)}]"
    elif allow_skip:
        default_hint = " [Enter = lewati]"

    while True:
        raw_input = _safe_input(f"  {prompt_label}{default_hint}: ")
        if raw_input == "":
            if default_value is not None:
                return default_value, None
            if allow_skip:
                return None, None
            console.print("  [bold red]Nilai wajib diisi (masukkan angka).[/bold red]")
            continue

        try:
            parsed = parse_economic_value(raw_input, spec.canonical_unit)
        except ValueError as exc:
            console.print(f"  [bold red]Format salah:[/bold red] {exc}")
            continue

        if parsed is None:
            if default_value is not None:
                return default_value, None
            if allow_skip:
                return None, None
            console.print("  [bold red]Nilai wajib diisi (tidak boleh kosong/N/A).[/bold red]")
            continue

        if parsed.normalization_note is not None:
            console.print(f"  [cyan]Catatan: {parsed.normalization_note}[/cyan]")

        plausibility = check_plausibility(indicator_key, parsed.value)
        if not plausibility.is_plausible:
            console.print(f"  [bold yellow]! {plausibility.message}[/bold yellow]")
            confirm = _safe_input("  Tetap gunakan nilai di luar batas wajar ini? [y/N]: ").lower()
            if confirm not in ("y", "ya", "yes"):
                console.print("  [yellow]Dibatalkan. Silakan ketik ulang angka yang benar.[/yellow]")
                continue

        return parsed.value, parsed.normalization_note


def _select_bundle_interactive(
    console: Console,
    *,
    allow_back: bool = False,
) -> Optional[ReleaseBundleSpec]:
    """Tampilkan menu bernomor ringkas untuk memilih paket berita atau indikator tunggal."""
    table = Table(
        title="Pilih Paket Berita Ekonomi AS",
        box=box.ROUNDED,
        expand=True,
        pad_edge=False,
        padding=(0, 1),
    )
    table.add_column("#", style="bold cyan", justify="right", no_wrap=True)
    table.add_column("Paket Berita", style="bold white", no_wrap=True)
    table.add_column("Komponen & Bobot", style="dim white")

    for idx, key in enumerate(MENU_BUNDLE_KEYS, start=1):
        bundle = RELEASE_BUNDLES[key]
        comps = ", ".join(
            f"{INDICATORS[k].display_name} ({int(w * 100)}%)"
            for k, w in bundle.weights.items()
        )
        table.add_row(str(idx), bundle.display_name, comps)
    custom_num = len(MENU_BUNDLE_KEYS) + 1
    table.add_row(str(custom_num), "Indikator Tunggal Bebas", "Pilih 1 indikator mana saja (bobot 100%)")
    if allow_back:
        table.add_row("0", "Kembali ke Menu Utama", "")
    console.print(table)

    hint = (
        f"Pilih nomor [0-{custom_num}] atau ketik nama (mis. ppi/cpi/nfp)"
        if allow_back
        else f"Pilih nomor [1-{custom_num}] atau ketik nama (mis. ppi/cpi/nfp)"
    )
    while True:
        choice = _safe_input(f"{hint}: ")
        if allow_back and choice in ("0", "q", "kembali"):
            return None
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(MENU_BUNDLE_KEYS):
                return RELEASE_BUNDLES[MENU_BUNDLE_KEYS[idx - 1]]
            if idx == custom_num:
                ind_keys = list(INDICATORS.keys())
                for i, ind_key in enumerate(ind_keys, start=1):
                    console.print(f"  {i:2d}. {INDICATORS[ind_key].display_name} [dim]({ind_key})[/dim]")
                while True:
                    sub = _safe_input(f"Pilih indikator [1-{len(ind_keys)}, 0=batal]: ")
                    if sub == "0":
                        break
                    if sub.isdigit() and 1 <= int(sub) <= len(ind_keys):
                        return make_single_release_bundle(ind_keys[int(sub) - 1])
                    console.print("[red]Pilihan indikator tidak valid.[/red]")
                continue
        else:
            try:
                return resolve_bundle(choice)
            except KeyError:
                console.print("[red]Pilihan tidak valid. Masukkan nomor menu atau nama paket.[/red]")


def _configure_regime_and_multiplier(
    settings: AppSettings,
    console: Console,
    *,
    current_regime: Optional[MarketRegime] = None,
    current_multiplier: Optional[Decimal] = None,
    force_multiplier: bool = False,
) -> tuple[MarketRegime, Decimal]:
    """Ubah Regime Pasar dan Pengali Makro dengan guardrail regime defensif."""
    regime = current_regime if current_regime is not None else settings.market_regime
    multiplier = current_multiplier if current_multiplier is not None else settings.macro_multiplier

    regimes = list(MarketRegime)
    console.print("\n[bold cyan]Pilih Regime Pasar:[/bold cyan]")
    for idx, reg in enumerate(regimes, start=1):
        rule = REGIME_RULES[reg]
        marker = " [bold green](AKTIF)[/bold green]" if reg == regime else ""
        console.print(
            f"  [{idx}] [bold white]{reg.label_id}[/bold white]{marker} "
            f"[dim](SELL >= +{rule.bearish_threshold} | BUY <= -{rule.bullish_threshold})[/dim]"
        )

    raw_reg = _safe_input(f"Regime [1-{len(regimes)}, Enter = tetap {regime.value}]: ")
    if raw_reg:
        if raw_reg.isdigit() and 1 <= int(raw_reg) <= len(regimes):
            regime = regimes[int(raw_reg) - 1]
        else:
            try:
                regime = MarketRegime(raw_reg.upper())
            except ValueError:
                console.print(
                    f"[yellow]Regime '{raw_reg}' tidak dikenal; tetap menggunakan {regime.value}.[/yellow]"
                )

    max_hint = "0.5 - 1.0 (regime defensif)" if (regime in DEFENSIVE_REGIMES and not force_multiplier) else "0.5 - 2.0"
    while True:
        raw_mult = _safe_input(f"Pengali Makro [{max_hint}, Enter = tetap {multiplier}]: ")
        if not raw_mult:
            break
        try:
            candidate, _ = validate_macro_multiplier(raw_mult, clamp=False)
            if regime in DEFENSIVE_REGIMES and candidate > Decimal("1.00") and not force_multiplier:
                console.print(
                    f"[bold yellow]! Regime defensif {regime.value} membatasi pengali ke maks 1.00x "
                    f"agar tidak memperlemah proteksi regime (gunakan --force-multiplier untuk memaksa). "
                    f"Dibatasi ke 1.00x.[/bold yellow]"
                )
                multiplier = Decimal("1.0")
            else:
                multiplier = candidate
            break
        except ValueError as exc:
            console.print(f"[bold red]{exc}[/bold red]")

    return regime, multiplier


def _execute_evaluation_pipeline(
    bundle: ReleaseBundleSpec,
    readings: dict[str, IndicatorReading],
    *,
    settings: AppSettings,
    market_regime: MarketRegime,
    macro_multiplier: Decimal,
    force_multiplier: bool,
    run_mode: RunMode,
    dry_run: bool,
    custom_log_path: Optional[Path],
    extra_warnings: tuple[str, ...],
    console: Console,
) -> tuple[int, Optional[ScoringResult]]:
    """Hitung skor -> tampilkan dashboard (<10ms) -> simpan CSV -> kirim Telegram."""
    t_start = time.perf_counter()
    try:
        result = evaluate_release(
            bundle,
            readings,
            market_regime=market_regime,
            macro_multiplier=macro_multiplier,
            force_multiplier=force_multiplier,
            run_mode=run_mode,
            extra_warnings=extra_warnings,
        )
    except ScoringValidationError as exc:
        console.print(f"[bold red]Gagal memvalidasi input:[/bold red] {exc}")
        return 1, None

    # Langkah 1: Tampilkan Dashboard Terminal Seketika (< 10ms)
    render_terminal_dashboard(result, console=console, dry_run=dry_run)

    # Langkah 2: Simpan ke Jurnal CSV Seketika (patuh dry_run ketat)
    journal = JournalLogger(settings.journal_path)
    write_res = journal.log_result(result, dry_run=dry_run, custom_path=custom_log_path)
    local_elapsed_ms = (time.perf_counter() - t_start) * 1000.0

    if write_res.written:
        console.print(
            f"[green]Jurnal tersimpan:[/green] {write_res.path} "
            f"[dim](waktu lokal: {local_elapsed_ms:.1f} ms)[/dim]"
        )
    else:
        console.print(
            f"[yellow]Jurnal dilewati:[/yellow] {write_res.reason} "
            f"[dim](waktu lokal: {local_elapsed_ms:.1f} ms)[/dim]"
        )

    # Langkah 3: Kirim Telegram Non-Blokir SETELAH Dashboard & Jurnal selesai
    notifier = TelegramNotifier.from_settings(settings)
    tg_res = notifier.send_scoring_alert(result, dry_run=dry_run)
    if tg_res.dry_run:
        console.print("[yellow]Telegram dilewati (Mode Latihan / dry-run aktif).[/yellow]")
    elif tg_res.sent:
        console.print(f"[green]Sinyal terkirim ke Telegram[/green] (percobaan={tg_res.attempts}).")
    else:
        console.print(f"[bold yellow]Telegram tidak terkirim:[/bold yellow] {tg_res.error}")

    return 0, result


def _render_prefill_summary(
    bundle: ReleaseBundleSpec,
    forecasts: dict[str, Optional[Decimal]],
    old_previous_map: dict[str, Optional[Decimal]],
    market_regime: MarketRegime,
    macro_multiplier: Decimal,
    matched_ts: Optional[datetime],
    console: Console,
) -> None:
    """Tampilkan ringkasan 1 layar pra-rilis agar pengguna cukup 1x Enter untuk ARMED."""
    table = Table(
        title=f"Ringkasan Pra-Rilis: {bundle.display_name}",
        box=box.ROUNDED,
        expand=True,
        pad_edge=False,
        padding=(0, 1),
    )
    table.add_column("Indikator", style="bold white")
    table.add_column("Bobot", justify="right", no_wrap=True)
    table.add_column("Forecast", justify="right", style="cyan", no_wrap=True)
    table.add_column("Previous", justify="right", style="dim white", no_wrap=True)
    table.add_column("Revisi?", justify="center", no_wrap=True)

    for ind_key, weight in bundle.weights.items():
        spec = INDICATORS[ind_key]
        fcst_s = format_indicator_value(forecasts.get(ind_key), spec.canonical_unit)
        prev_s = format_indicator_value(old_previous_map.get(ind_key), spec.canonical_unit)
        rev_flag = "YA" if ind_key == bundle.primary_revision_indicator else "-"
        table.add_row(
            spec.display_name,
            f"{int(weight * 100)}%",
            fcst_s,
            prev_s,
            rev_flag,
        )

    console.print(table)
    jadwal_txt = (
        f"Jadwal rilis: {format_wib(matched_ts)} ({format_et(matched_ts)})"
        if matched_ts is not None
        else "Jadwal rilis: input manual"
    )
    console.print(
        f"[dim]{jadwal_txt}  |  Regime: {market_regime.label_id}  |  "
        f"Pengali: {macro_multiplier}x[/dim]"
    )


def _run_single_bundle_manual(
    bundle: ReleaseBundleSpec,
    *,
    settings: AppSettings,
    console: Console,
    schedule: Optional[ScheduleFetchResult],
    market_regime: MarketRegime,
    macro_multiplier: Decimal,
    force_multiplier: bool,
    dry_run: bool,
    custom_log_path: Optional[Path],
    allow_regime_edit: bool,
) -> tuple[int, Optional[ScoringResult], Optional[datetime]]:
    """Jalankan satu alur input manual (Pra-Rilis -> SIAP TEMBAK -> Evaluasi)."""
    prefill: dict[str, tuple[Optional[Decimal], Optional[Decimal]]] = {}
    extra_warnings: tuple[str, ...] = ()
    matched_ts: Optional[datetime] = None

    if schedule is not None:
        prefill, extra_warnings, matched_ts = extract_prefill_for_bundle(bundle, schedule)
        for warn in extra_warnings:
            console.print(f"[bold yellow]! {warn}[/bold yellow]")

    forecasts: dict[str, Optional[Decimal]] = {
        k: prefill.get(k, (None, None))[0] for k in bundle.weights
    }
    old_previous_map: dict[str, Optional[Decimal]] = {
        k: prefill.get(k, (None, None))[1] for k in bundle.weights
    }
    notes_map: dict[str, list[str]] = {k: [] for k in bundle.weights}

    has_any_prefill_fcst = any(v is not None for v in forecasts.values())
    need_setup_prompts = not has_any_prefill_fcst

    if has_any_prefill_fcst:
        _render_prefill_summary(
            bundle,
            forecasts,
            old_previous_map,
            market_regime,
            macro_multiplier,
            matched_ts,
            console,
        )
        action = _safe_input(
            "Tekan [Enter] untuk LANGSUNG SIAP TEMBAK, atau ketik [u] untuk ubah Forecast/Regime: "
        ).lower()
        if action in ("u", "ubah", "e", "edit"):
            need_setup_prompts = True

    if need_setup_prompts:
        if allow_regime_edit and has_any_prefill_fcst:
            market_regime, macro_multiplier = _configure_regime_and_multiplier(
                settings,
                console,
                current_regime=market_regime,
                current_multiplier=macro_multiplier,
                force_multiplier=force_multiplier,
            )
        console.print(
            f"\n[bold cyan]TAHAP 1 — Pengaturan Pra-Rilis ({bundle.display_name}):[/bold cyan]"
        )
        for ind_key in bundle.weights:
            spec = INDICATORS[ind_key]
            pf_fcst = forecasts[ind_key]
            pf_prev = old_previous_map[ind_key]
            arah_txt = "naik -> USD kuat" if spec.polarity > 0 else "naik -> USD lemah"
            console.print(
                f"[bold white]{spec.display_name}[/bold white] "
                f"[dim](satuan={spec.canonical_unit.value}, std={spec.historical_std_dev}, {arah_txt})[/dim]"
            )
            fcst, fcst_note = _prompt_value_with_guardrail(
                "Forecast",
                ind_key,
                console=console,
                default_value=pf_fcst,
                allow_skip=len(bundle.weights) > 1,
            )
            if fcst_note:
                notes_map[ind_key].append(f"Forecast {spec.display_name}: {fcst_note}")
            forecasts[ind_key] = fcst

            if ind_key == bundle.primary_revision_indicator:
                old_prev, prev_note = _prompt_value_with_guardrail(
                    "Previous Lama (untuk cek revisi)",
                    ind_key,
                    console=console,
                    default_value=pf_prev,
                    allow_skip=True,
                )
                if prev_note:
                    notes_map[ind_key].append(f"Previous Lama {spec.display_name}: {prev_note}")
                old_previous_map[ind_key] = old_prev

    if not any(v is not None for v in forecasts.values()):
        console.print(
            "[bold red]Minimal 1 indikator harus memiliki Forecast. Membatalkan input.[/bold red]"
        )
        return 1, None, matched_ts

    while True:
        console.print(
            Panel(
                "SIAP TEMBAK (ARMED) — Ketik angka AKTUAL segera setelah berita dirilis.\n"
                "[dim]Tekan Enter untuk melewati sub-indikator opsional atau mempertahankan Previous lama.[/dim]",
                title=f"SIAP TEMBAK: {bundle.display_name}",
                border_style="bold green",
                box=box.HEAVY,
            )
        )

        readings: dict[str, IndicatorReading] = {}
        run_notes_map: dict[str, list[str]] = {k: list(v) for k, v in notes_map.items()}
        for ind_key in bundle.weights:
            spec = INDICATORS[ind_key]
            fcst = forecasts[ind_key]
            if fcst is None:
                readings[ind_key] = IndicatorReading(
                    indicator_key=ind_key,
                    actual=None,
                    forecast=None,
                    old_previous=old_previous_map[ind_key],
                    revised_previous=old_previous_map[ind_key],
                    normalization_notes=tuple(run_notes_map[ind_key]),
                )
                continue

            fcst_str = format_indicator_value(fcst, spec.canonical_unit)
            actual_val, actual_note = _prompt_value_with_guardrail(
                f"{spec.display_name} AKTUAL (Fcst {fcst_str})",
                ind_key,
                console=console,
                default_value=None,
                allow_skip=len(bundle.weights) > 1,
            )
            if actual_note:
                run_notes_map[ind_key].append(f"Aktual {spec.display_name}: {actual_note}")

            old_prev = old_previous_map[ind_key]
            rev_prev = old_prev
            if ind_key == bundle.primary_revision_indicator and old_prev is not None:
                rev_val, rev_note = _prompt_value_with_guardrail(
                    f"Revisi Previous {spec.display_name}",
                    ind_key,
                    console=console,
                    default_value=old_prev,
                    allow_skip=True,
                )
                if rev_note:
                    run_notes_map[ind_key].append(f"Revisi Previous {spec.display_name}: {rev_note}")
                rev_prev = rev_val if rev_val is not None else old_prev

            readings[ind_key] = IndicatorReading(
                indicator_key=ind_key,
                actual=actual_val,
                forecast=fcst,
                old_previous=old_prev,
                revised_previous=rev_prev,
                normalization_notes=tuple(run_notes_map[ind_key]),
            )

        exit_code, scored = _execute_evaluation_pipeline(
            bundle,
            readings,
            settings=settings,
            market_regime=market_regime,
            macro_multiplier=macro_multiplier,
            force_multiplier=force_multiplier,
            run_mode=RunMode.MANUAL_CLI,
            dry_run=dry_run,
            custom_log_path=custom_log_path,
            extra_warnings=extra_warnings,
            console=console,
        )

        if sys.stdin.isatty():
            again = _safe_input(
                "\nKetik [r] untuk input ulang (koreksi typo), atau tekan [Enter] lanjut: "
            ).lower()
            if again in ("r", "ulang", "re"):
                continue
        return exit_code, scored, matched_ts


def run_manual_workflow(
    settings: AppSettings,
    console: Console,
    *,
    bundle_arg: Optional[str] = None,
    cli_regime: Optional[MarketRegime] = None,
    cli_multiplier: Optional[Decimal] = None,
    force_multiplier: bool = False,
    dry_run: bool = False,
    custom_log_path: Optional[Path] = None,
    use_prefill: bool = True,
    interactive_loop: bool = False,
) -> int:
    """Mode Input Manual Cepat (mendukung evaluasi berurutan lintas-paket [SERENTAK])."""
    dry_badge = " [MODE LATIHAN]" if dry_run else ""
    console.print(
        Panel(
            "Siapkan Forecast & Previous sebelum berita keluar, lalu ketik angka Aktual "
            "tepat saat rilis untuk mendapatkan sinyal dalam hitungan milidetik.\n"
            "[dim]Format bebas: 0.3% | 0,3% | -0,2% | 250K | 250,000 | 1.2M | 0.0%[/dim]",
            title=f"Mode Input Cepat Manual{dry_badge}",
            border_style="cyan",
            box=box.ROUNDED,
        )
    )

    # Dukung multi-paket via koma (--bundle gdp,claims) atau 1 paket
    bundles_to_run: list[ReleaseBundleSpec] = []
    if bundle_arg:
        raw_parts = [part.strip() for part in bundle_arg.split(",") if part.strip()]
        for part in raw_parts:
            try:
                bundles_to_run.append(resolve_bundle(part))
            except KeyError as exc:
                console.print(f"[bold red]{exc}[/bold red]")
                return 1
    else:
        selected = _select_bundle_interactive(console, allow_back=interactive_loop)
        if selected is None:
            return 0
        bundles_to_run.append(selected)

    schedule: Optional[ScheduleFetchResult] = None
    if use_prefill:
        schedule = fetch_enriched_schedule(settings, force_refresh=False)
        for warn in schedule.warnings:
            console.print(f"[yellow]! {warn}[/yellow]")
        if schedule.suggest_thin_liquidity and schedule.thin_liquidity_alert:
            console.print(f"[bold yellow]! {schedule.thin_liquidity_alert}[/bold yellow]")

    market_regime = cli_regime if cli_regime is not None else settings.market_regime
    macro_multiplier = cli_multiplier if cli_multiplier is not None else settings.macro_multiplier

    # Deteksi otomatis pasangan paket [SERENTAK] jika user memilih 1 paket dari jadwal
    if len(bundles_to_run) == 1 and schedule is not None:
        _, _, first_ts = extract_prefill_for_bundle(bundles_to_run[0], schedule)
        concurrent_keys = find_concurrent_bundles_at_timestamp(schedule, first_ts)
        companion_keys = [k for k in concurrent_keys if k != bundles_to_run[0].key]
        if companion_keys:
            comp_names = ", ".join(RELEASE_BUNDLES[k].display_name for k in companion_keys)
            console.print(
                Panel(
                    f"Terdeteksi paket rilis [SERENTAK] di waktu yang sama: [bold]{comp_names}[/bold].\n"
                    "Sistem dapat mengevaluasi semua paket serentak secara berurutan untuk "
                    "mendeteksi KONFLIK LINTAS-PAKET secara otomatis.",
                    title="Deteksi Rilis Serentak Lintas-Paket",
                    border_style="yellow",
                    box=box.ROUNDED,
                )
            )
            if sys.stdin.isatty():
                eval_all = _safe_input(
                    "Evaluasi semua paket serentak sekaligus dalam 1 sesi? [Y/n]: "
                ).lower()
                if eval_all in ("", "y", "ya", "yes"):
                    for c_key in companion_keys:
                        bundles_to_run.append(RELEASE_BUNDLES[c_key])

    session_results: list[ScoringResult] = []
    last_code = 0
    for idx, b_spec in enumerate(bundles_to_run, start=1):
        if len(bundles_to_run) > 1:
            console.print(
                f"\n[bold magenta]>>> Paket Serentak {idx}/{len(bundles_to_run)}: "
                f"{b_spec.display_name}[/bold magenta]"
            )
        code, scored, _ = _run_single_bundle_manual(
            b_spec,
            settings=settings,
            console=console,
            schedule=schedule,
            market_regime=market_regime,
            macro_multiplier=macro_multiplier,
            force_multiplier=force_multiplier,
            dry_run=dry_run,
            custom_log_path=custom_log_path,
            allow_regime_edit=(cli_regime is None or cli_multiplier is None) and idx == 1,
        )
        last_code = code
        if scored is not None:
            session_results.append(scored)

    # Evaluasi Konflik Lintas-Paket bila 2+ paket dievaluasi dalam satu sesi rilis
    if len(session_results) >= 2:
        cross_eval = evaluate_cross_bundle_conflict(session_results)
        render_cross_bundle_summary(cross_eval, console=console, dry_run=dry_run)
        notifier = TelegramNotifier.from_settings(settings)
        tg_cross = notifier.send_cross_bundle_alert(cross_eval, dry_run=dry_run)
        if tg_cross.dry_run:
            console.print("[yellow]Ringkasan lintas-paket Telegram dilewati (Mode Latihan).[/yellow]")
        elif tg_cross.sent:
            console.print("[green]Ringkasan evaluasi lintas-paket terkirim ke Telegram.[/green]")
        else:
            console.print(
                f"[bold yellow]Ringkasan lintas-paket Telegram tidak terkirim:[/bold yellow] {tg_cross.error}"
            )

    return last_code


def run_poll_workflow(
    settings: AppSettings,
    console: Console,
    *,
    bundle_arg: Optional[str] = None,
    cli_regime: Optional[MarketRegime] = None,
    cli_multiplier: Optional[Decimal] = None,
    force_multiplier: bool = False,
    dry_run: bool = False,
    custom_log_path: Optional[Path] = None,
    interactive_loop: bool = False,
) -> int:
    """Mode Auto-Poll (Biquote gratis atau Finnhub/TradingEconomics) dengan fallback manual."""
    provider = create_provider(settings)
    if settings.calendar_provider not in (
        CalendarProviderType.BIQUOTE,
        CalendarProviderType.FINNHUB,
        CalendarProviderType.TRADINGECONOMICS,
    ):
        console.print(
            f"[bold yellow]Auto-poll memerlukan provider 'biquote' (gratis), 'finnhub', atau "
            f"'tradingeconomics'; saat ini CALENDAR_PROVIDER='{settings.calendar_provider.value}'. "
            f"Beralih ke Mode Input Manual Cepat.[/bold yellow]"
        )
        return run_manual_workflow(
            settings,
            console,
            bundle_arg=bundle_arg,
            cli_regime=cli_regime,
            cli_multiplier=cli_multiplier,
            force_multiplier=force_multiplier,
            dry_run=dry_run,
            custom_log_path=custom_log_path,
            interactive_loop=interactive_loop,
        )

    if bundle_arg:
        try:
            bundle = resolve_bundle(bundle_arg.split(",")[0].strip())
        except KeyError as exc:
            console.print(f"[bold red]{exc}[/bold red]")
            return 1
    else:
        selected = _select_bundle_interactive(console, allow_back=interactive_loop)
        if selected is None:
            return 0
        bundle = selected

    market_regime = cli_regime if cli_regime is not None else settings.market_regime
    macro_multiplier = cli_multiplier if cli_multiplier is not None else settings.macro_multiplier

    try:
        schedule = fetch_enriched_schedule(settings, force_refresh=True)
    except ProviderFallbackError as exc:
        console.print(f"[bold yellow]! {exc}[/bold yellow]")
        return run_manual_workflow(
            settings,
            console,
            bundle_arg=bundle.key,
            cli_regime=market_regime,
            cli_multiplier=macro_multiplier,
            force_multiplier=force_multiplier,
            dry_run=dry_run,
            custom_log_path=custom_log_path,
            interactive_loop=interactive_loop,
        )

    for warn in schedule.warnings:
        console.print(f"[bold yellow]! {warn}[/bold yellow]")

    if not schedule.events and schedule.warnings:
        console.print("[cyan]Provider tidak dapat dihubungi. Beralih ke Mode Input Manual...[/cyan]")
        return run_manual_workflow(
            settings,
            console,
            bundle_arg=bundle.key,
            cli_regime=market_regime,
            cli_multiplier=macro_multiplier,
            force_multiplier=force_multiplier,
            dry_run=dry_run,
            custom_log_path=custom_log_path,
            interactive_loop=interactive_loop,
        )

    _, extra_warnings, target_ts_utc = extract_prefill_for_bundle(
        bundle,
        schedule,
        allow_past_fallback=False,
        past_grace_minutes=10,
    )
    if target_ts_utc is None:
        console.print(
            f"[bold yellow]Tidak ada jadwal rilis aktif/mendatang minggu ini untuk "
            f"{bundle.display_name}.[/bold yellow]\n"
            "[cyan]Beralih ke Mode Input Manual Cepat agar Anda bisa langsung memasukkan angka...[/cyan]"
        )
        return run_manual_workflow(
            settings,
            console,
            bundle_arg=bundle.key,
            cli_regime=market_regime,
            cli_multiplier=macro_multiplier,
            force_multiplier=force_multiplier,
            dry_run=dry_run,
            custom_log_path=custom_log_path,
            interactive_loop=interactive_loop,
        )

    wait_minutes = (target_ts_utc - now_utc()).total_seconds() / 60.0
    if wait_minutes > 30 and sys.stdin.isatty():
        console.print(
            f"[yellow]Jadwal rilis berikutnya untuk {bundle.display_name} adalah "
            f"{format_wib(target_ts_utc)} ({wait_minutes:.0f} menit lagi).[/yellow]"
        )
        proceed = _safe_input(
            "Tetap tunggu Auto-Poll sekarang? [y/N] (ketik 'n' untuk kembali/manual): "
        ).lower()
        if proceed not in ("y", "ya", "yes"):
            return 0

    console.print(
        f"[bold cyan]Auto-Poll aktif untuk {bundle.display_name}[/bold cyan] via "
        f"[bold]{provider.provider_name.upper()}[/bold] pada "
        f"{format_wib(target_ts_utc)} / {format_et(target_ts_utc)} (jendela T-10d s/d T+60d)..."
    )

    store = ProcessedEventStore(settings.processed_events_path)
    readings, failure_reason = poll_for_bundle_release(
        provider,
        bundle,
        target_ts_utc,
        store,
        dry_run=dry_run,
    )

    if failure_reason is not None or readings is None:
        console.print(f"[bold yellow]{failure_reason}[/bold yellow]")
        if failure_reason and failure_reason.startswith("DUPLICATE_BLOCKED"):
            return 0
        console.print("[cyan]Beralih otomatis ke Mode Input Manual Cepat...[/cyan]")
        return run_manual_workflow(
            settings,
            console,
            bundle_arg=bundle.key,
            cli_regime=market_regime,
            cli_multiplier=macro_multiplier,
            force_multiplier=force_multiplier,
            dry_run=dry_run,
            custom_log_path=custom_log_path,
            interactive_loop=interactive_loop,
        )

    code, _ = _execute_evaluation_pipeline(
        bundle,
        readings,
        settings=settings,
        market_regime=market_regime,
        macro_multiplier=macro_multiplier,
        force_multiplier=force_multiplier,
        run_mode=RunMode.AUTO_POLL,
        dry_run=dry_run,
        custom_log_path=custom_log_path,
        extra_warnings=extra_warnings,
        console=console,
    )
    return code


def _run_telegram_test(
    settings: AppSettings,
    console: Console,
    *,
    dry_run: bool = False,
) -> int:
    """Jalankan uji koneksi Telegram dan tampilkan hasil dalam Bahasa Indonesia."""
    notifier = TelegramNotifier.from_settings(settings)
    tg_res = notifier.send_test_message(dry_run=dry_run)
    if tg_res.dry_run:
        console.print(
            Panel(
                tg_res.message_preview,
                title="Pratinjau Pesan Tes Telegram [MODE LATIHAN / DRY-RUN]",
                border_style="yellow",
            )
        )
        return 0
    if tg_res.sent:
        console.print(
            f"[bold green]BERHASIL:[/bold green] Pesan tes Telegram terkirim "
            f"(HTTP {tg_res.status_code}, percobaan={tg_res.attempts})."
        )
        return 0
    console.print(f"[bold red]GAGAL:[/bold red] {tg_res.error}")
    return 1


def run_interactive_home(
    settings: AppSettings,
    console: Console,
    *,
    initial_regime: Optional[MarketRegime] = None,
    initial_multiplier: Optional[Decimal] = None,
    force_multiplier: bool = False,
    initial_dry_run: bool = False,
    show_all: bool = False,
    custom_log_path: Optional[Path] = None,
) -> int:
    """Menu Utama Interaktif saat pengguna menjalankan `python main.py` tanpa argumen."""
    active_regime = initial_regime if initial_regime is not None else settings.market_regime
    active_multiplier = initial_multiplier if initial_multiplier is not None else settings.macro_multiplier
    dry_run = initial_dry_run
    auto_thin_note: Optional[str] = None

    # Deteksi otomatis Bank Holiday H / H+1 untuk peringatan & default THIN_LIQUIDITY
    startup_schedule = fetch_enriched_schedule(settings, force_refresh=False)
    if startup_schedule.suggest_thin_liquidity and startup_schedule.thin_liquidity_alert:
        auto_thin_note = startup_schedule.thin_liquidity_alert
        if initial_regime is None:
            active_regime = MarketRegime.THIN_LIQUIDITY

    while True:
        if auto_thin_note:
            console.print(
                Panel(
                    f"{auto_thin_note}\n"
                    f"[dim]Regime sesi otomatis diarahkan ke THIN_LIQUIDITY (bisa diubah kapan saja di Menu [4]).[/dim]",
                    title="Peringatan Likuiditas Tipis (Bank Holiday Terdeteksi)",
                    border_style="bold yellow",
                    box=box.ROUNDED,
                )
            )

        tg_status = (
            "[green]AKTIF[/green]"
            if (
                settings.telegram_enabled
                and settings.telegram_bot_token
                and settings.telegram_chat_id
                and "REPLACE_WITH_YOUR_BOTFATHER_TOKEN" not in settings.telegram_bot_token
            )
            else "[yellow]NONAKTIF / BELUM DIISI[/yellow]"
        )
        dry_status = "[bold yellow]ON (Latihan — Aman)[/bold yellow]" if dry_run else "[green]OFF (Live)[/green]"

        status_line = (
            f"Provider: [bold cyan]{settings.calendar_provider.value.upper()}[/bold cyan]  |  "
            f"Regime: [bold white]{active_regime.value}[/bold white] ({active_multiplier}x)\n"
            f"Telegram: {tg_status}  |  Mode Latihan: {dry_status}"
        )

        menu_body = (
            f"{status_line}\n\n"
            "  [bold cyan][1][/bold cyan] [bold white]Input Cepat Manual[/bold white]     "
            "[dim]- Mode utama saat rilis (< 1 detik)[/dim]\n"
            "  [bold cyan][2][/bold cyan] [bold white]Jadwal Berita USD[/bold white]      "
            "[dim]- Jadwal terfilter XAUUSD + FOMC/Fed[/dim]\n"
            "  [bold cyan][3][/bold cyan] [bold white]Auto-Poll Otomatis[/bold white]     "
            "[dim]- Ambil data aktual live otomatis[/dim]\n"
            "  [bold cyan][4][/bold cyan] [bold white]Ubah Regime / Pengali[/bold white]  "
            "[dim]- Ganti Regime & Pengali sesi ini[/dim]\n"
            "  [bold cyan][5][/bold cyan] [bold white]Tes Kirim Telegram[/bold white]     "
            "[dim]- Cek koneksi Bot Telegram Anda[/dim]\n"
            "  [bold cyan][6][/bold cyan] [bold white]Toggle Mode Latihan[/bold white]    "
            "[dim]- Dry-Run (tanpa simpan/kirim)[/dim]\n"
            "  [bold cyan][7][/bold cyan] [bold white]Radar Berita Non-USD[/bold white]   "
            "[dim]- Pantau EUR/GBP/JPY/CNY/AUD/CAD/CHF[/dim]\n"
            "  [bold cyan][0][/bold cyan] [dim]Keluar[/dim]"
        )

        console.print(
            Panel(
                menu_body,
                title="SISTEM ANALISIS BERITA EKONOMI XAUUSD (GOLD)",
                border_style="bold yellow" if dry_run else "bold cyan",
                box=box.HEAVY,
                padding=(1, 2),
            )
        )

        choice = _safe_input("Pilih menu [0-7]: ")
        if choice == "0" or choice.lower() in ("q", "quit", "keluar", "exit"):
            console.print("[dim]Sampai jumpa! Selamat trading disiplin.[/dim]")
            return 0
        if choice == "1":
            run_manual_workflow(
                settings,
                console,
                cli_regime=active_regime,
                cli_multiplier=active_multiplier,
                force_multiplier=force_multiplier,
                dry_run=dry_run,
                custom_log_path=custom_log_path,
                use_prefill=True,
                interactive_loop=True,
            )
        elif choice == "2":
            schedule = fetch_enriched_schedule(settings, force_refresh=False)
            _render_schedule(schedule, console, show_all=show_all)
        elif choice == "3":
            run_poll_workflow(
                settings,
                console,
                cli_regime=active_regime,
                cli_multiplier=active_multiplier,
                force_multiplier=force_multiplier,
                dry_run=dry_run,
                custom_log_path=custom_log_path,
                interactive_loop=True,
            )
        elif choice == "4":
            active_regime, active_multiplier = _configure_regime_and_multiplier(
                settings,
                console,
                current_regime=active_regime,
                current_multiplier=active_multiplier,
                force_multiplier=force_multiplier,
            )
            console.print(
                f"[green]Pengaturan sesi diperbarui:[/green] "
                f"{active_regime.label_id} | Pengali {active_multiplier}x\n"
                f"[dim]{REGIME_RULES[active_regime].note}[/dim]"
            )
        elif choice == "5":
            _run_telegram_test(settings, console, dry_run=dry_run)
        elif choice == "6":
            dry_run = not dry_run
            ket = "AKTIF (tidak kirim Telegram / tidak tulis CSV produksi)" if dry_run else "NONAKTIF (mode LIVE)"
            console.print(f"[bold yellow]Mode Latihan sekarang: {ket}.[/bold yellow]")
        elif choice == "7":
            valid_list = ", ".join(NON_USD_RADAR_CURRENCIES.keys())
            raw_curr = _safe_input(f"Filter mata uang ({valid_list}, Enter = SEMUA): ").upper()
            curr_filter = raw_curr if raw_curr in NON_USD_RADAR_CURRENCIES else "ALL"
            if raw_curr and curr_filter == "ALL":
                console.print(
                    f"[yellow]Mata uang '{raw_curr}' tidak dikenal; menampilkan semua mata uang Non-USD.[/yellow]"
                )
            inc_med_raw = _safe_input("Sertakan berita dampak SEDANG (Medium)? [y/N]: ").lower()
            inc_med = inc_med_raw in ("y", "ya", "yes")
            radar = fetch_non_usd_radar(
                settings,
                include_medium=inc_med,
                currency=curr_filter,
                force_refresh=False,
            )
            _render_non_usd_radar(
                radar,
                console,
                currency=curr_filter,
                include_medium=inc_med,
            )
        else:
            console.print("[red]Pilihan tidak valid. Ketik angka 0 sampai 7.[/red]")


def build_arg_parser() -> argparse.ArgumentParser:
    """Bangun parser argumen CLI (tanpa argumen akan membuka Menu Utama Interaktif)."""
    parser = argparse.ArgumentParser(
        prog="xauusd-news",
        description=(
            "Sistem Analisis Berita Ekonomi XAUUSD (Gold) Semi-Otomatis.\n"
            "Jalankan tanpa argumen (`python main.py`) untuk membuka Menu Utama Interaktif."
        ),
    )
    mode_group = parser.add_mutually_exclusive_group(required=False)
    mode_group.add_argument(
        "--schedule",
        action="store_true",
        help="Tampilkan jadwal berita ekonomi AS terfilter XAUUSD (WIB & ET).",
    )
    mode_group.add_argument(
        "--manual",
        action="store_true",
        help="Masuk langsung ke Mode Input Manual Cepat.",
    )
    mode_group.add_argument(
        "--poll",
        action="store_true",
        help="Jalankan Auto-Poll (Biquote gratis atau Finnhub/TradingEconomics) dengan fallback manual.",
    )
    mode_group.add_argument(
        "--test-telegram",
        action="store_true",
        help="Kirim pesan tes HTML ke Telegram untuk verifikasi kredensial.",
    )
    mode_group.add_argument(
        "--radar",
        action="store_true",
        help="Tampilkan Radar Berita Non-USD (EUR/GBP/JPY/CNY/AUD/CAD/CHF, read-only).",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Mode latihan: blokir pengiriman Telegram live dan penulisan ke news_journal.csv produksi.",
    )
    parser.add_argument(
        "--bundle",
        type=str,
        default=None,
        help="Pilih langsung 1 atau beberapa paket dipisah koma (mis. ppi, gdp,claims, PPI_BUNDLE).",
    )
    parser.add_argument(
        "--regime",
        type=str,
        default=None,
        choices=[r.value for r in MarketRegime],
        help="Timpa MARKET_REGIME dari .env.",
    )
    parser.add_argument(
        "--multiplier",
        type=str,
        default=None,
        help="Timpa MACRO_MULTIPLIER dari .env (ketat dalam [0.5, 2.0]).",
    )
    parser.add_argument(
        "--force-multiplier",
        action="store_true",
        help="Izinkan MACRO_MULTIPLIER > 1.00 pada regime defensif (GEOPOLITICAL_RISK / THIN_LIQUIDITY).",
    )
    parser.add_argument(
        "--all",
        dest="show_all",
        action="store_true",
        help="Tampilkan juga event non-XAUUSD (Crude Oil, Natural Gas, energi) pada jadwal.",
    )
    parser.add_argument(
        "--log-path",
        type=Path,
        default=None,
        help="Path kustom file CSV jurnal (diizinkan meskipun --dry-run aktif).",
    )
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        help="Abaikan cache lokal saat menggunakan --schedule.",
    )
    parser.add_argument(
        "--no-prefill",
        action="store_true",
        help="Lewati pengisian otomatis Forecast/Previous di mode --manual.",
    )
    parser.add_argument(
        "--include-medium",
        action="store_true",
        help="Sertakan berita dampak SEDANG (Medium) pada mode --radar.",
    )
    parser.add_argument(
        "--currency",
        type=str,
        default="ALL",
        help="Filter mata uang untuk --radar (ALL, EUR, GBP, JPY, CNY, AUD, CAD, CHF).",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """Titik masuk utama aplikasi CLI."""
    console = Console()
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    settings = load_settings()

    for cfg_warn in settings.config_warnings:
        console.print(f"[bold yellow]! Peringatan konfigurasi: {cfg_warn}[/bold yellow]")

    cli_regime: Optional[MarketRegime] = MarketRegime(args.regime) if args.regime else None
    cli_multiplier: Optional[Decimal] = None
    if args.multiplier is not None:
        try:
            cli_multiplier, _ = validate_macro_multiplier(args.multiplier, clamp=False)
        except ValueError as exc:
            console.print(f"[bold red]Parameter --multiplier tidak valid:[/bold red] {exc}")
            return 2

    try:
        if args.test_telegram:
            return _run_telegram_test(settings, console, dry_run=args.dry_run)

        if args.schedule:
            schedule = fetch_enriched_schedule(
                settings,
                force_refresh=args.force_refresh,
            )
            _render_schedule(schedule, console, show_all=args.show_all)
            return 0

        if args.radar:
            curr = args.currency.strip().upper()
            if curr != "ALL" and curr not in NON_USD_RADAR_CURRENCIES:
                console.print(
                    f"[bold red]Parameter --currency '{args.currency}' tidak valid.[/bold red] "
                    f"Pilih ALL atau: {', '.join(NON_USD_RADAR_CURRENCIES.keys())}."
                )
                return 2
            radar = fetch_non_usd_radar(
                settings,
                include_medium=args.include_medium,
                currency=curr,
                force_refresh=args.force_refresh,
            )
            _render_non_usd_radar(
                radar,
                console,
                currency=curr,
                include_medium=args.include_medium,
            )
            return 0

        if args.manual:
            return run_manual_workflow(
                settings,
                console,
                bundle_arg=args.bundle,
                cli_regime=cli_regime,
                cli_multiplier=cli_multiplier,
                force_multiplier=args.force_multiplier,
                dry_run=args.dry_run,
                custom_log_path=args.log_path,
                use_prefill=not args.no_prefill,
            )

        if args.poll:
            return run_poll_workflow(
                settings,
                console,
                bundle_arg=args.bundle,
                cli_regime=cli_regime,
                cli_multiplier=cli_multiplier,
                force_multiplier=args.force_multiplier,
                dry_run=args.dry_run,
                custom_log_path=args.log_path,
            )

        return run_interactive_home(
            settings,
            console,
            initial_regime=cli_regime,
            initial_multiplier=cli_multiplier,
            force_multiplier=args.force_multiplier,
            initial_dry_run=args.dry_run,
            show_all=args.show_all,
            custom_log_path=args.log_path,
        )
    except (KeyboardInterrupt, UserCancelledInput):
        console.print("\n[yellow]Sesi dihentikan oleh pengguna.[/yellow]")
        return 130
    except Exception as exc:
        safe_msg = sanitize_secrets(str(exc), settings.secret_values())
        console.print(f"[bold red]Terjadi kesalahan tak terduga:[/bold red] {safe_msg}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
