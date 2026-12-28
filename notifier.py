"""Dashboard terminal Rich kontras tinggi dan pengirim notifikasi Telegram HTML (Bahasa Indonesia)."""

from __future__ import annotations

import html
import sys
import time
from typing import Optional, Sequence

import requests

try:
    from rich import box
    from rich.console import Console, Group
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    HAS_RICH = True
except ImportError:  # pragma: no cover - fallback ringan pada serverless tanpa rich
    HAS_RICH = False
    box = None  # type: ignore[assignment]
    Console = None  # type: ignore[assignment,misc]
    Group = None  # type: ignore[assignment,misc]
    Panel = None  # type: ignore[assignment,misc]
    Table = None  # type: ignore[assignment,misc]
    Text = None  # type: ignore[assignment,misc]

from config import INDICATORS, PRE_EXECUTION_CHECKLIST
from models import (
    AppSettings,
    CrossBundleEvaluation,
    CrossBundleStatus,
    ScoringResult,
    SignalBias,
    TelegramDispatchResult,
)
from utils import (
    format_et,
    format_indicator_value,
    format_signed_decimal,
    format_wib,
    now_utc,
    quantize_decimal,
    sanitize_secrets,
)

TELEGRAM_TIMEOUT: tuple[float, float] = (2.0, 4.0)  # (connect_s, read_s)
TELEGRAM_RETRY_BACKOFF_S: float = 0.5
TELEGRAM_MAX_ATTEMPTS: int = 2  # 1 percobaan awal + 1 retry saat gangguan jaringan sementara


def _signal_style(signal_bias: SignalBias) -> tuple[str, str]:
    """Kembalikan pasangan (gaya_teks, warna_border) untuk setiap SignalBias."""
    if signal_bias == SignalBias.BULLISH:
        return "bold green", "green"
    if signal_bias == SignalBias.BEARISH:
        return "bold red", "red"
    if signal_bias == SignalBias.CONFLICT:
        return "bold yellow", "yellow"
    return "dim white", "bright_black"


def _signal_telegram_badge(signal_bias: SignalBias) -> str:
    """Kembalikan label cepat kontras tinggi untuk header pesan Telegram."""
    if signal_bias == SignalBias.BULLISH:
        return "[BUY XAUUSD]"
    if signal_bias == SignalBias.BEARISH:
        return "[SELL XAUUSD]"
    if signal_bias == SignalBias.CONFLICT:
        return "[KONFLIK - TUNGGU 15M]"
    return "[TIDAK ENTRY]"


def _safe_console_text(text: str, console: Console) -> str:
    """Ganti simbol yang tidak didukung terminal non-UTF-8 secara aman."""
    encoding = getattr(console.file, "encoding", None) or sys.stdout.encoding or "utf-8"
    try:
        text.encode(encoding)
        return text
    except UnicodeEncodeError:
        return (
            text.replace("→", "->")
            .replace("—", "-")
            .replace("±", "+/-")
            .replace("σ", "sigma")
        )


def render_terminal_dashboard(
    result: ScoringResult,
    *,
    console: Optional[Console] = None,
    dry_run: bool = False,
) -> None:
    """Tampilkan dashboard hasil analisis berita XAUUSD seketika di terminal."""
    if not HAS_RICH:
        print(f"[{result.signal_bias.value}] {result.bundle_name} | Skor: {format_signed_decimal(result.final_composite)}")
        return
    active_console = console if console is not None else Console()
    text_style, border_style = _signal_style(result.signal_bias)
    def safe(txt: str) -> str:
        return _safe_console_text(txt, active_console)

    # 1. Banner Sinyal Utama
    dry_tag = "  [MODE LATIHAN / DRY-RUN]" if dry_run else ""
    header_text = Text()
    header_text.append(safe(f"{result.signal_bias.value}{dry_tag}\n"), style=text_style)
    header_text.append(
        safe(
            f"Skor Akhir: {format_signed_decimal(result.final_composite)}  |  "
            f"Kekuatan: {result.magnitude.label_id}  |  "
            f"Pengali: {quantize_decimal(result.macro_multiplier, 2)}x"
        ),
        style="bold white" if result.signal_bias != SignalBias.NO_TRADE else "dim white",
    )

    # 2. Metadata Ringkas
    meta_table = Table.grid(padding=(0, 2))
    meta_table.add_column(style="bold cyan", no_wrap=True)
    meta_table.add_column(style="white")
    meta_table.add_row("Paket Berita", safe(result.bundle_name))
    meta_table.add_row("Mode Jalan", safe(result.run_mode.label_id))
    meta_table.add_row("Waktu (WIB)", safe(result.timestamp_wib))
    meta_table.add_row("Waktu (ET)", safe(result.timestamp_et))
    meta_table.add_row(
        "Regime Pasar",
        safe(
            f"{result.market_regime.label_id} "
            f"(SELL >= +{result.regime_rule.bearish_threshold} | "
            f"BUY <= -{result.regime_rule.bullish_threshold})"
        ),
    )
    meta_table.add_row("Catatan Regime", safe(result.regime_rule.note))

    # 3. Tabel Komponen Rilis
    comp_table = Table(
        title="Rincian Komponen (Tanda + = USD Kuat / XAUUSD Turun, Tanda - = XAUUSD Naik)",
        box=box.SIMPLE_HEAVY,
        expand=True,
        padding=(0, 1),
        pad_edge=False,
        show_lines=False,
    )
    comp_table.add_column("Indikator", style="bold white", no_wrap=True)
    comp_table.add_column("Aktual", justify="right", no_wrap=True)
    comp_table.add_column("Forecast", justify="right", no_wrap=True)
    comp_table.add_column("Prev -> Rev", justify="right", no_wrap=True)
    comp_table.add_column("Z-Score", justify="right", no_wrap=True)
    comp_table.add_column("Bobot", justify="right", no_wrap=True)

    for comp in result.components:
        actual_str = format_indicator_value(comp.actual, comp.unit) if comp.is_active else "LEWATI"
        forecast_str = format_indicator_value(comp.forecast, comp.unit)
        if comp.old_previous is not None or comp.revised_previous is not None:
            old_str = format_indicator_value(comp.old_previous, comp.unit)
            rev_str = (
                format_indicator_value(comp.revised_previous, comp.unit)
                if comp.revised_previous is not None
                else old_str
            )
            prev_rev_str = f"{old_str} -> {rev_str}"
        else:
            prev_rev_str = "-"

        if comp.is_active and comp.z_score is not None:
            z_str = format_signed_decimal(comp.z_score)
            if comp.was_capped:
                z_str = f"{z_str} (BATAS)"
            z_style = (
                "bold red"
                if comp.z_score > 0
                else ("bold green" if comp.z_score < 0 else "white")
            )
            weight_str = f"{quantize_decimal(comp.normalized_weight * 100, 1)}%"
        else:
            z_str = "-"
            z_style = "dim"
            weight_str = "0.0%"

        comp_table.add_row(
            safe(comp.display_name),
            actual_str,
            forecast_str,
            prev_rev_str,
            Text(z_str, style=z_style),
            weight_str,
        )

    # 4. Ringkasan Skor Komposit
    score_table = Table.grid(padding=(0, 2))
    score_table.add_column(style="bold cyan", no_wrap=True)
    score_table.add_column(justify="right", style="bold white", no_wrap=True)
    score_table.add_column(style="bold cyan", no_wrap=True)
    score_table.add_column(justify="right", style="bold white")

    rev_detail = format_signed_decimal(result.revision_contribution)
    if result.revision_z_score is not None and result.revision_indicator is not None:
        rev_name = INDICATORS[result.revision_indicator].display_name
        rev_detail = (
            f"{rev_detail} (Z_rev={format_signed_decimal(result.revision_z_score)}, {rev_name})"
        )

    score_table.add_row(
        "Komposit Primer",
        format_signed_decimal(result.primary_composite),
        "Efek Revisi",
        safe(rev_detail),
    )
    score_table.add_row(
        "Komposit Mentah",
        format_signed_decimal(result.raw_composite),
        "Pengali Makro",
        f"{quantize_decimal(result.macro_multiplier, 2)}x",
    )
    score_table.add_row(
        "Skor Akhir",
        Text(format_signed_decimal(result.final_composite), style=text_style),
        "Kekuatan Sinyal",
        Text(result.magnitude.label_id, style=text_style),
    )

    body_sections: list[object] = [
        header_text,
        Text(""),
        meta_table,
        Text(""),
        comp_table,
        score_table,
    ]

    # 5. Peringatan & Konflik
    all_alerts: list[str] = list(result.conflict_reasons) + list(result.warnings)
    if all_alerts:
        warn_text = Text()
        for idx, alert in enumerate(all_alerts):
            prefix = "" if idx == 0 else "\n"
            warn_text.append(f"{prefix}! {safe(alert)}", style="bold yellow")
        body_sections.append(Text(""))
        body_sections.append(
            Panel(warn_text, title="Peringatan & Filter Risiko", border_style="yellow", box=box.ROUNDED)
        )

    if result.normalization_notes:
        notes_text = Text(
            "\n".join(f"* {safe(note)}" for note in result.normalization_notes),
            style="cyan",
        )
        body_sections.append(
            Panel(notes_text, title="Catatan Normalisasi Input", border_style="cyan", box=box.ROUNDED)
        )

    # 6. Checklist Pra-Eksekusi Manual
    checklist_text = Text("\n".join(PRE_EXECUTION_CHECKLIST), style="white")
    body_sections.append(Text(""))
    body_sections.append(
        Panel(
            checklist_text,
            title="Checklist Pra-Eksekusi (Wajib Cek Sebelum Entry)",
            border_style="blue",
            box=box.ROUNDED,
        )
    )

    outer_panel = Panel(
        Group(*body_sections),
        title="Analisis Berita Ekonomi XAUUSD",
        border_style=border_style,
        box=box.HEAVY,
        padding=(1, 2),
    )
    active_console.print(outer_panel)


def render_cross_bundle_summary(
    evaluation: CrossBundleEvaluation,
    *,
    console: Optional[Console] = None,
    dry_run: bool = False,
) -> None:
    """Tampilkan ringkasan gabungan lintas-paket untuk rilis [SERENTAK]."""
    if not HAS_RICH:
        print(f"[{evaluation.status.value}] {evaluation.conflict_summary or ''}")
        return
    active_console = console if console is not None else Console()

    def safe(txt: str) -> str:
        return _safe_console_text(txt, active_console)

    if evaluation.status == CrossBundleStatus.CROSS_CONFLICT:
        header_style, border_style = "bold yellow", "yellow"
    elif evaluation.status in (CrossBundleStatus.ALIGNED, CrossBundleStatus.SINGLE_DOMINANT):
        valid_bias = next(
            (r.signal_bias for r in evaluation.results if r.signal_bias in (SignalBias.BULLISH, SignalBias.BEARISH)),
            SignalBias.NO_TRADE,
        )
        header_style, border_style = _signal_style(valid_bias)
    else:
        header_style, border_style = "dim white", "bright_black"

    dry_tag = "  [MODE LATIHAN]" if dry_run else ""
    header = Text(safe(f"{evaluation.status.value}{dry_tag}"), style=header_style)

    table = Table(
        title="Perbandingan Paket Rilis Serentak",
        box=box.SIMPLE_HEAVY,
        expand=True,
        pad_edge=False,
        padding=(0, 1),
    )
    table.add_column("Paket Berita", style="bold white")
    table.add_column("Skor Akhir", justify="right", no_wrap=True)
    table.add_column("Kekuatan", justify="center", no_wrap=True)
    table.add_column("Sinyal Individual", style="white")

    for res in evaluation.results:
        sig_style, _ = _signal_style(res.signal_bias)
        table.add_row(
            safe(res.bundle_name),
            Text(format_signed_decimal(res.final_composite), style=sig_style),
            res.magnitude.label_id,
            Text(safe(res.signal_bias.value), style=sig_style),
        )

    sections: list[object] = [header, Text(""), table]
    if evaluation.warnings:
        warn_txt = Text("\n".join(f"! {safe(w)}" for w in evaluation.warnings), style="bold yellow")
        sections.append(
            Panel(warn_txt, title="Evaluasi Risiko Lintas-Paket", border_style="yellow", box=box.ROUNDED)
        )

    active_console.print(
        Panel(
            Group(*sections),
            title="Ringkasan Evaluasi Rilis Serentak XAUUSD",
            border_style=border_style,
            box=box.HEAVY,
            padding=(1, 2),
        )
    )


def build_cross_bundle_telegram_html(
    evaluation: CrossBundleEvaluation,
    *,
    dry_run: bool = False,
) -> str:
    """Susun pesan HTML Telegram Bahasa Indonesia untuk hasil evaluasi lintas-paket [SERENTAK]."""
    esc = html.escape
    dry_prefix = "[LATIHAN] " if dry_run else ""
    badge = (
        "[KONFLIK LINTAS-PAKET - TUNGGU 15M]"
        if evaluation.status == CrossBundleStatus.CROSS_CONFLICT
        else f"[{evaluation.status.value}]"
    )
    lines: list[str] = [
        f"<b>{esc(dry_prefix + badge)}</b>",
        f"<b>Status Gabungan:</b> {esc(evaluation.status.value)}",
        "",
        "<b>Ringkasan Paket Serentak:</b>",
    ]
    for res in evaluation.results:
        lines.append(
            f"- <b>{esc(res.bundle_name)}</b>: Skor <code>{esc(format_signed_decimal(res.final_composite))}</code> "
            f"({esc(res.magnitude.label_id)}) -&gt; {esc(res.signal_bias.value)}"
        )

    if evaluation.warnings:
        lines.append("")
        lines.append("<b>Peringatan Lintas-Paket:</b>")
        for warn in evaluation.warnings:
            lines.append(f"! {esc(warn)}")

    lines.append("")
    lines.append("<b>Checklist Pra-Eksekusi:</b>")
    for item in PRE_EXECUTION_CHECKLIST:
        lines.append(f"<code>{esc(item)}</code>")

    return "\n".join(lines)


def build_telegram_html(result: ScoringResult, *, dry_run: bool = False) -> str:
    """Susun pesan Telegram HTML (parse_mode='HTML') Bahasa Indonesia dengan html.escape()."""
    esc = html.escape
    badge = _signal_telegram_badge(result.signal_bias)
    dry_prefix = "[LATIHAN] " if dry_run else ""

    lines: list[str] = [
        f"<b>{esc(dry_prefix + badge)} {esc(result.signal_bias.value)}</b>",
        f"<b>Paket:</b> {esc(result.bundle_name)}",
        f"<b>Skor Akhir:</b> <code>{esc(format_signed_decimal(result.final_composite))}</code> "
        f"| <b>Kekuatan:</b> {esc(result.magnitude.label_id)}",
        f"<b>Regime:</b> {esc(result.market_regime.label_id)} "
        f"(<code>SELL &gt;= +{esc(str(result.regime_rule.bearish_threshold))}</code> | "
        f"<code>BUY &lt;= -{esc(str(result.regime_rule.bullish_threshold))}</code>)",
        f"<i>{esc(result.regime_rule.note)}</i>",
        f"<b>WIB:</b> <code>{esc(result.timestamp_wib)}</code>",
        f"<b>ET:</b> <code>{esc(result.timestamp_et)}</code>",
        "",
        "<b>Rincian Komponen:</b>",
    ]

    for comp in result.components:
        if comp.is_active and comp.z_score is not None:
            actual_str = format_indicator_value(comp.actual, comp.unit)
            forecast_str = format_indicator_value(comp.forecast, comp.unit)
            z_str = format_signed_decimal(comp.z_score)
            weight_str = f"{quantize_decimal(comp.normalized_weight * 100, 1)}%"
            rev_segment = ""
            if comp.old_previous is not None and comp.revised_previous is not None:
                old_s = format_indicator_value(comp.old_previous, comp.unit)
                rev_s = format_indicator_value(comp.revised_previous, comp.unit)
                rev_segment = f" | Prev: <code>{esc(old_s)}</code> -&gt; <code>{esc(rev_s)}</code>"
            lines.append(
                f"- <b>{esc(comp.display_name)}</b>: "
                f"Akt <code>{esc(actual_str)}</code> vs Fcst <code>{esc(forecast_str)}</code>"
                f"{rev_segment} | Z=<code>{esc(z_str)}</code> ({esc(weight_str)})"
            )
        else:
            lines.append(f"- {esc(comp.display_name)}: <i>DILEWATI</i>")

    lines.extend(
        [
            "",
            f"<b>Ringkasan:</b> Primer <code>{esc(format_signed_decimal(result.primary_composite))}</code>"
            f" | Revisi <code>{esc(format_signed_decimal(result.revision_contribution))}</code>"
            f" | Pengali <code>{esc(str(quantize_decimal(result.macro_multiplier, 2)))}x</code>"
            f" | Akhir <code>{esc(format_signed_decimal(result.final_composite))}</code>",
        ]
    )

    all_alerts = list(result.conflict_reasons) + list(result.warnings)
    if all_alerts:
        lines.append("")
        lines.append("<b>Peringatan:</b>")
        for alert in all_alerts:
            lines.append(f"! {esc(alert)}")

    lines.append("")
    lines.append("<b>Checklist Pra-Eksekusi:</b>")
    for item in PRE_EXECUTION_CHECKLIST:
        lines.append(f"<code>{esc(item)}</code>")

    return "\n".join(lines)


class TelegramNotifier:
    """Pengirim notifikasi Telegram Bot API aman-rahasia dengan timeout ketat & 1 retry."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        *,
        enabled: bool = True,
        extra_secrets: Sequence[str] = (),
        session: Optional[requests.Session] = None,
    ) -> None:
        self._bot_token = bot_token.strip()
        self._chat_id = chat_id.strip()
        self._enabled = enabled
        self._secrets = tuple(
            s for s in (self._bot_token, *extra_secrets) if s and len(s.strip()) >= 4
        )
        self._owns_session = session is None
        self._session = session if session is not None else requests.Session()

    def close(self) -> None:
        """Tutup sesi HTTP internal agar tidak menyisakan socket terbuka."""
        if self._owns_session:
            self._session.close()

    @classmethod
    def from_settings(cls, settings: AppSettings) -> TelegramNotifier:
        """Buat instance notifier langsung dari AppSettings tervalidasi."""
        return cls(
            bot_token=settings.telegram_bot_token,
            chat_id=settings.telegram_chat_id,
            enabled=settings.telegram_enabled,
            extra_secrets=settings.secret_values(),
        )

    def _sanitize(self, text: str) -> str:
        """Sensor token bot dan seluruh API key dari pesan log/error."""
        return sanitize_secrets(text, self._secrets)

    def send_html_message(
        self,
        html_message: str,
        *,
        dry_run: bool = False,
    ) -> TelegramDispatchResult:
        """Kirim pesan HTML ke Telegram dengan timeout (2.0, 4.0) & maks 1 retry."""
        if dry_run:
            return TelegramDispatchResult(
                sent=False,
                dry_run=True,
                status_code=None,
                attempts=0,
                message_preview=html_message,
                error=None,
            )

        if not self._enabled:
            return TelegramDispatchResult(
                sent=False,
                dry_run=False,
                status_code=None,
                attempts=0,
                message_preview=html_message,
                error="Notifikasi Telegram dimatikan (TELEGRAM_ENABLED=false di .env).",
            )

        if (
            not self._bot_token
            or not self._chat_id
            or "REPLACE_WITH_YOUR_BOTFATHER_TOKEN" in self._bot_token
        ):
            return TelegramDispatchResult(
                sent=False,
                dry_run=False,
                status_code=None,
                attempts=0,
                message_preview=html_message,
                error="TELEGRAM_BOT_TOKEN atau TELEGRAM_CHAT_ID belum diisi dengan benar di .env.",
            )

        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        payload = {
            "chat_id": self._chat_id,
            "text": html_message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }

        last_error: Optional[str] = None
        last_status: Optional[int] = None
        attempts_made = 0

        try:
            for attempt in range(1, TELEGRAM_MAX_ATTEMPTS + 1):
                attempts_made = attempt
                try:
                    response = self._session.post(
                        url,
                        json=payload,
                        timeout=TELEGRAM_TIMEOUT,
                    )
                    last_status = response.status_code
                    if response.status_code == 200:
                        ok_flag = True
                        try:
                            body_json = response.json()
                            if isinstance(body_json, dict) and body_json.get("ok") is False:
                                ok_flag = False
                                last_error = self._sanitize(
                                    f"Telegram API ok=false: {body_json.get('description', 'error')}"
                                )
                        except ValueError:
                            ok_flag = True

                        if ok_flag:
                            return TelegramDispatchResult(
                                sent=True,
                                dry_run=False,
                                status_code=200,
                                attempts=attempts_made,
                                message_preview=html_message,
                                error=None,
                            )
                        break

                    safe_body = self._sanitize(response.text[:300])
                    last_error = f"Telegram API HTTP {response.status_code}: {safe_body}"
                    # Retry HANYA pada error server/limit sementara
                    is_transient = response.status_code == 429 or response.status_code >= 500
                    if not is_transient:
                        break
                except requests.RequestException as exc:
                    last_error = self._sanitize(f"Gangguan jaringan Telegram: {exc}")

                if attempt < TELEGRAM_MAX_ATTEMPTS:
                    time.sleep(TELEGRAM_RETRY_BACKOFF_S)
        finally:
            self.close()

        return TelegramDispatchResult(
            sent=False,
            dry_run=False,
            status_code=last_status,
            attempts=attempts_made,
            message_preview=html_message,
            error=self._sanitize(last_error or "Error Telegram tidak diketahui"),
        )

    def send_scoring_alert(
        self,
        result: ScoringResult,
        *,
        dry_run: bool = False,
    ) -> TelegramDispatchResult:
        """Format dan kirim hasil ScoringResult ke Telegram."""
        html_message = build_telegram_html(result, dry_run=dry_run)
        return self.send_html_message(html_message, dry_run=dry_run)

    def send_cross_bundle_alert(
        self,
        evaluation: CrossBundleEvaluation,
        *,
        dry_run: bool = False,
    ) -> TelegramDispatchResult:
        """Format dan kirim ringkasan konflik/konfirmasi lintas-paket ke Telegram."""
        html_message = build_cross_bundle_telegram_html(evaluation, dry_run=dry_run)
        return self.send_html_message(html_message, dry_run=dry_run)

    def send_test_message(self, *, dry_run: bool = False) -> TelegramDispatchResult:
        """Kirim pesan uji konektivitas Telegram (--test-telegram)."""
        ts = now_utc()
        esc = html.escape
        checklist_lines = "\n".join(f"<code>{esc(item)}</code>" for item in PRE_EXECUTION_CHECKLIST)
        message = (
            "<b>[TES KONEKSI] Sistem Analisis Berita Ekonomi XAUUSD</b>\n"
            "Koneksi Bot Telegram aktif dan siap menerima sinyal (<code>parse_mode=HTML</code>).\n"
            f"<b>WIB:</b> <code>{esc(format_wib(ts))}</code>\n"
            f"<b>ET:</b> <code>{esc(format_et(ts))}</code>\n\n"
            "<b>Checklist Pra-Eksekusi:</b>\n"
            f"{checklist_lines}"
        )
        return self.send_html_message(message, dry_run=dry_run)
