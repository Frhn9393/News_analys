"""Jurnal kalibrasi pasca-berita berbasis CSV (utf-8-sig) dengan proteksi dry-run ketat."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from models import JournalWriteResult, ScoringResult
from utils import serialize_decimal

JOURNAL_COLUMNS: tuple[str, ...] = (
    "Timestamp_WIB",
    "Timestamp_ET",
    "Run_Mode",
    "Bundle_Name",
    "Market_Regime",
    "Macro_Multiplier",
    "Components_JSON",
    "Primary_Composite",
    "Revision_Contribution",
    "Raw_Composite",
    "Final_Composite",
    "Magnitude",
    "Signal_Bias",
    "Warnings",
    "XAU_Move_1m",
    "XAU_Move_5m",
    "XAU_Move_15m",
    "Max_Spread",
    "Execution_Notes",
)


def serialize_components_json(result: ScoringResult) -> str:
    """Serialisasi bacaan komponen dan Z-score sebagai JSON string Decimal presisi."""
    payload = [
        {
            "indicator": comp.indicator_key,
            "display_name": comp.display_name,
            "unit": comp.unit.value,
            "polarity": comp.polarity,
            "active": comp.is_active,
            "actual": serialize_decimal(comp.actual),
            "forecast": serialize_decimal(comp.forecast),
            "old_previous": serialize_decimal(comp.old_previous),
            "revised_previous": serialize_decimal(comp.revised_previous),
            "raw_weight": serialize_decimal(comp.raw_weight, places=4),
            "normalized_weight": serialize_decimal(comp.normalized_weight, places=4),
            "z_score": serialize_decimal(comp.z_score, places=4),
            "was_capped": comp.was_capped,
        }
        for comp in result.components
    ]
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def build_journal_row(
    result: ScoringResult,
    *,
    xau_move_1m: str = "",
    xau_move_5m: str = "",
    xau_move_15m: str = "",
    max_spread: str = "",
    execution_notes: str = "",
) -> dict[str, str]:
    """Bangun satu kamus baris 19 kolom sesuai skema news_journal.csv."""
    combined_warnings = list(result.conflict_reasons) + list(result.warnings)
    return {
        "Timestamp_WIB": result.timestamp_wib,
        "Timestamp_ET": result.timestamp_et,
        "Run_Mode": result.run_mode.value,
        "Bundle_Name": result.bundle_name,
        "Market_Regime": result.market_regime.value,
        "Macro_Multiplier": serialize_decimal(result.macro_multiplier, places=2) or "",
        "Components_JSON": serialize_components_json(result),
        "Primary_Composite": serialize_decimal(result.primary_composite, places=4) or "",
        "Revision_Contribution": serialize_decimal(result.revision_contribution, places=4) or "",
        "Raw_Composite": serialize_decimal(result.raw_composite, places=4) or "",
        "Final_Composite": serialize_decimal(result.final_composite, places=4) or "",
        "Magnitude": result.magnitude.value,
        "Signal_Bias": result.signal_bias.value,
        "Warnings": " | ".join(combined_warnings),
        "XAU_Move_1m": xau_move_1m,
        "XAU_Move_5m": xau_move_5m,
        "XAU_Move_15m": xau_move_15m,
        "Max_Spread": max_spread,
        "Execution_Notes": execution_notes,
    }


def export_journal_rows_to_csv_bytes(rows: Sequence[Mapping[str, Any]]) -> bytes:
    """Konversi daftar baris jurnal (19 kolom) menjadi bytes CSV ber-BOM utf-8-sig."""
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer,
        fieldnames=JOURNAL_COLUMNS,
        extrasaction="ignore",
        lineterminator="\r\n",
    )
    writer.writeheader()
    for row in rows:
        sanitized_row = {
            col: "" if row.get(col) is None else str(row.get(col))
            for col in JOURNAL_COLUMNS
        }
        writer.writerow(sanitized_row)
    return buffer.getvalue().encode("utf-8-sig")


class JournalLogger:
    """Menambahkan catatan evaluasi rilis ke news_journal.csv dengan encoding utf-8-sig."""

    def __init__(self, production_path: Path) -> None:
        self.production_path = production_path.resolve()

    def log_result(
        self,
        result: ScoringResult,
        *,
        dry_run: bool = False,
        custom_path: Optional[Path] = None,
        xau_move_1m: str = "",
        xau_move_5m: str = "",
        xau_move_15m: str = "",
        max_spread: str = "",
        execution_notes: str = "",
    ) -> JournalWriteResult:
        """Tambahkan satu baris evaluasi rilis ke jurnal CSV.

        Invarian:
          `dry_run=True` SELALU memblokir penulisan ke `production_path`. Penulisan saat
          `dry_run=True` HANYA diizinkan bila `custom_path` terpisah diberikan secara eksplisit.
        """
        if dry_run:
            if custom_path is None:
                return JournalWriteResult(
                    written=False,
                    path=self.production_path,
                    reason="Mode latihan (dry-run) aktif: penulisan ke news_journal.csv produksi diblokir.",
                )
            resolved_custom = custom_path.resolve()
            if resolved_custom == self.production_path:
                return JournalWriteResult(
                    written=False,
                    path=self.production_path,
                    reason="Mode latihan (dry-run) aktif: path kustom sama dengan CSV produksi; penulisan diblokir.",
                )
            target_path = resolved_custom
        else:
            target_path = custom_path.resolve() if custom_path is not None else self.production_path

        target_path.parent.mkdir(parents=True, exist_ok=True)
        needs_header = (not target_path.exists()) or target_path.stat().st_size == 0

        row = build_journal_row(
            result,
            xau_move_1m=xau_move_1m,
            xau_move_5m=xau_move_5m,
            xau_move_15m=xau_move_15m,
            max_spread=max_spread,
            execution_notes=execution_notes,
        )

        with target_path.open("a", encoding="utf-8-sig", newline="") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=JOURNAL_COLUMNS)
            if needs_header:
                writer.writeheader()
            writer.writerow(row)
            csv_file.flush()

        return JournalWriteResult(
            written=True,
            path=target_path,
            reason=f"Baris evaluasi tersimpan ke {target_path}.",
        )
