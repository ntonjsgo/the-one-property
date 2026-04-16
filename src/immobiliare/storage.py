"""Storage Parquet partizionato per snapshot_date.

Ogni run giornaliero produce un file separato, così si possono fare diff
tra giorni (nuovi annunci, ritiri, variazioni di prezzo) senza perdere storia.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Iterable

import polars as pl

DATA_ROOT = Path("data/raw")


def snapshot_path(snapshot_date: date | None = None) -> Path:
    d = snapshot_date or date.today()
    path = DATA_ROOT / f"snapshot_date={d.isoformat()}"
    path.mkdir(parents=True, exist_ok=True)
    return path / "listings.parquet"


def write_snapshot(rows: Iterable[dict], snapshot_date: date | None = None) -> Path:
    rows_list = list(rows)
    if not rows_list:
        raise ValueError("Nessun annuncio da salvare")

    df = pl.DataFrame(rows_list, infer_schema_length=None)
    df = df.with_columns(pl.lit((snapshot_date or date.today()).isoformat()).alias("snapshot_date"))

    path = snapshot_path(snapshot_date)
    df.write_parquet(path, compression="zstd")
    return path


def list_snapshots() -> list[Path]:
    if not DATA_ROOT.exists():
        return []
    return sorted(DATA_ROOT.glob("snapshot_date=*/listings.parquet"))
