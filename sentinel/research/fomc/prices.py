"""Import and retain versioned adjusted-close snapshots for the FOMC study."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import closing
import csv
from datetime import UTC, date, datetime
from functools import cache
from hashlib import sha256
from io import StringIO
import json
from math import isfinite
import os
from pathlib import Path
import sqlite3

from sentinel.research.fomc.study import (
    PRICE_END,
    PRICE_START,
    Dataset,
    PriceInfo,
    Prices,
    Snapshot,
    Ticker,
    sessions,
)

ADJUSTMENT = "Split- and cash-distribution-adjusted daily close (USD)"


def snapshot_path() -> Path:
    """Resolve the local quantitative research database."""
    return Path(os.getenv("SENTINEL_QUANT_DB") or ".sentinel/quant.sqlite3")


def validate(rows: Iterable[Mapping[str, str]]) -> Prices:
    """Validate normalized records before any changes to local storage."""
    valid_days = {day for day in sessions().days if PRICE_START <= day <= PRICE_END}
    prices: Prices = {ticker: {} for ticker in Ticker}
    for index, row in enumerate(rows, start=1):
        try:
            ticker = Ticker(row["ticker"])
            day = date.fromisoformat(row["session"])
            close = float(row["adjusted_close"])
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError(
                f"Invalid price record {index}. Expected ticker, session, adjusted_close."
            ) from exc
        if day not in valid_days:
            raise ValueError(f"{day} is outside the supported 2021-2025 trading sessions.")
        if not isfinite(close) or not 0.000001 <= close <= 1_000_000:
            raise ValueError(f"Invalid USD close for {ticker} on {day}.")
        if day in prices[ticker]:
            raise ValueError(f"Duplicate close for {ticker} on {day}.")
        prices[ticker][day] = close
    missing = [ticker for ticker, series in prices.items() if not series]
    if missing:
        raise ValueError(f"Missing price series for {', '.join(missing)}.")
    return prices


def read_csv(path: Path) -> Prices:
    """Load a sourced CSV with one USD adjusted close per ticker and session."""
    reader = csv.DictReader(StringIO(path.read_text(encoding="utf-8-sig"), newline=""))
    if not {"ticker", "session", "adjusted_close"}.issubset(reader.fieldnames or []):
        raise ValueError("Expected CSV columns ticker, session, adjusted_close.")
    return validate(reader)


def _serialize(prices: Prices) -> str:
    return json.dumps(
        {
            ticker: {day.isoformat(): close for day, close in series.items()}
            for ticker, series in prices.items()
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def activate(path: Path, prices: Prices, source: str, show_closes: bool) -> PriceInfo:
    """Atomically retain a snapshot and select it for subsequent historical reads."""
    source = source.strip()
    if not source or len(source) > 1000:
        raise ValueError("Provide a source and usage provenance of up to 1000 characters.")
    stored = _serialize(prices)
    identity = json.dumps([source, ADJUSTMENT, show_closes, stored], separators=(",", ":"))
    info = PriceInfo(
        id=sha256(identity.encode()).hexdigest(),
        source=source,
        retrieved_at=datetime.now(UTC),
        adjustment=ADJUSTMENT,
        show_closes=show_closes,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS snapshots (id TEXT PRIMARY KEY, info TEXT, prices TEXT)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS selection (slot INTEGER PRIMARY KEY, id TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT OR IGNORE INTO snapshots VALUES (?, ?, ?)",
            (info.id, info.model_dump_json(), stored),
        )
        connection.execute(
            "INSERT INTO selection VALUES (1, ?) ON CONFLICT(slot) DO UPDATE SET id=excluded.id",
            (info.id,),
        )
        saved = connection.execute("SELECT info FROM snapshots WHERE id=?", (info.id,)).fetchone()
        return PriceInfo.model_validate_json(saved[0])


def load(path: Path, dataset: Dataset, snapshot_id: str | None = None) -> Snapshot | None:
    """Read the selected snapshot without creating a database for first-time readers."""
    if dataset == Dataset.DEMO:
        if snapshot_id is not None and snapshot_id != demo().info.id:
            raise ValueError("Unknown demo snapshot.")
        return demo()
    if not path.exists():
        if snapshot_id:
            raise ValueError("Unknown historical snapshot.")
        return None
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        if snapshot_id:
            saved = connection.execute(
                "SELECT info, prices FROM snapshots WHERE id=?", (snapshot_id,)
            ).fetchone()
        else:
            saved = connection.execute(
                "SELECT snapshots.info, snapshots.prices FROM snapshots "
                "JOIN selection ON snapshots.id=selection.id WHERE selection.slot=1"
            ).fetchone()
    if saved is None:
        if snapshot_id:
            raise ValueError("Unknown historical snapshot.")
        return None
    return Snapshot(
        PriceInfo.model_validate_json(saved[0]),
        {
            Ticker(ticker): {date.fromisoformat(day): close for day, close in series.items()}
            for ticker, series in json.loads(saved[1]).items()
        },
    )


def _noise(label: str) -> float:
    value = int.from_bytes(sha256(label.encode()).digest()[:4])
    return value / (2**32 - 1) - 0.5


@cache
def demo() -> Snapshot:
    """Generate deterministic fictional closes without any vendor data."""
    specs = {
        Ticker.SPY: (100, 0.016),
        Ticker.QQQ: (110, 0.022),
        Ticker.SHY: (85, 0.0015),
        Ticker.TLT: (120, 0.012),
    }
    prices: Prices = {ticker: {} for ticker in Ticker}
    days = [day for day in sessions().days if PRICE_START <= day <= PRICE_END]
    for ticker, (initial, scale) in specs.items():
        close = float(initial)
        for day in days:
            common = _noise(day.isoformat())
            market = common if ticker in {Ticker.SPY, Ticker.QQQ} else -common
            close *= 1 + scale * (market + _noise(f"{ticker}:{day}") / 2)
            prices[ticker][day] = round(close, 4)
    return Snapshot(
        PriceInfo(
            id=f"synthetic-{sha256(_serialize(prices).encode()).hexdigest()}",
            source="Sentinel synthetic prices",
            retrieved_at=None,
            adjustment="Fictional daily closes",
            show_closes=True,
            synthetic=True,
        ),
        prices,
    )
