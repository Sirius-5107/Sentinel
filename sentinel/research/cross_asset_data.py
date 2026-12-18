"""Validate cross-asset imports and retain atomic, addressable local snapshots."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from importlib.resources import files
from io import BytesIO
import json
from math import isfinite
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from bs4 import BeautifulSoup
import httpx

from sentinel.research.cross_asset import (
    INSTRUMENTS,
    DataSeries,
    Event,
    Family,
    ScheduledRelease,
    Series,
    Snapshot,
    Unit,
    _market_closes,
)

TREASURY = "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml"
BRENT = "https://www.eia.gov/dnav/pet/hist/rbrted.htm"
FX_ORIGIN = "https://fred.stlouisfed.org/series/DEXINUS"
FX_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv"
CMDI_SOURCE = "https://www.newyorkfed.org/research/policy/cmdi"
CMDI_DATA = (
    "https://www.newyorkfed.org/medialibrary/research/interactives/data/"
    "cmdi/cmdi_interactive_data.xlsx"
)
YEARS = range(2021, 2026)


def path() -> Path:
    """Resolve the local store for cross-asset observations."""
    return Path(os.getenv("SENTINEL_CROSS_ASSET_DB") or ".sentinel/cross-asset.sqlite3")


def _url(raw: str) -> str:
    link = urlsplit(raw.strip())
    if link.scheme != "https" or not link.hostname or link.username or link.password:
        raise ValueError("Sources require a public HTTPS URL without credentials.")
    return link.geturl()


def series_csv(
    key: Series, file: Path, source: str, source_url: str, display_inputs: bool
) -> DataSeries:
    """Read one calendar column, one value column, and optional local-time overrides."""
    if key in {Series.US2Y, Series.US10Y, Series.CURVE}:
        raise ValueError(
            "Refresh the Treasury tenors and derived spread together with backfill-markets."
        )
    if not source.strip():
        raise ValueError("Provide the series source and usage reference.")
    spec = INSTRUMENTS[key]
    values: dict[date, float | None] = {}
    clocks: dict[date, time] = {}
    with file.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not {"date", "value"}.issubset(reader.fieldnames or []):
            raise ValueError("Series CSV must contain date,value columns.")
        for line, row in enumerate(reader, start=2):
            try:
                day = date.fromisoformat(row["date"])
                if day in values:
                    raise ValueError("duplicate observation date")
                raw = row["value"].strip()
                value = float(raw) if raw else None
                if value is not None and (
                    not isfinite(value)
                    or abs(value) > 1e9
                    or (spec.unit == Unit.PERCENT and value < 1e-9)
                ):
                    raise ValueError("unsupported observation value")
                if row.get("local_time"):
                    if spec.xnys or spec.zone is None or key == Series.USDINR:
                        raise ValueError("this series does not support a local-time override")
                    clock = time.fromisoformat(row["local_time"])
                    if clock.tzinfo is not None:
                        raise ValueError("local_time must be a clock time without a UTC offset")
                    clocks[day] = clock
                values[day] = value
            except (AttributeError, TypeError, ValueError) as exc:
                raise ValueError(f"Invalid series CSV line {line}: {exc}") from exc
    if not values or all(value is None for value in values.values()):
        raise ValueError("Series CSV contains no observations.")
    if spec.xnys:
        dates = _market_closes()
        if set(values) - dates.keys():
            raise ValueError("CSV contains dates outside the supported XNYS sessions (2021-2025).")
        first, last = min(values), max(values)
        values = {day: values.get(day) for day in dates if first <= day <= last}
    return DataSeries(
        source=source.strip(),
        source_url=_url(source_url),
        values=values,
        retrieved_at=datetime.now(UTC),
        display_inputs=display_inputs,
        times=clocks,
    )


def event_csv(file: Path) -> list[Event]:
    """Read explicitly timestamped release or disclosure records."""
    found: dict[datetime, Event] = {}
    with file.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not {"released_at", "title", "source_url"}.issubset(reader.fieldnames or []):
            raise ValueError("Event CSV must contain released_at,title,source_url columns.")
        for index, row in enumerate(reader, start=2):
            try:
                event = Event.model_validate(
                    {key: row[key] for key in Event.model_fields if row.get(key)}
                )
                if (
                    event.released_at.utcoffset() is None
                    or not event.title.strip()
                    or event.released_at in found
                ):
                    raise ValueError("provide a timezone-aware, unique release timestamp and title")
                event.source_url = _url(event.source_url)
                found[event.released_at] = event
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid event CSV line {index}: {exc}") from exc
    if not found:
        raise ValueError("Event CSV is empty.")
    return sorted(found.values(), key=lambda event: event.released_at)


def _read(connection: sqlite3.Connection, snapshot_id: str | None) -> tuple[str, Snapshot]:
    exists = connection.execute("SELECT 1 FROM sqlite_master WHERE name='cross_asset'").fetchone()
    if exists and snapshot_id:
        record = connection.execute(
            "SELECT id, payload FROM cross_asset WHERE id=?", (snapshot_id,)
        ).fetchone()
    elif exists:
        record = connection.execute(
            "SELECT id, payload FROM cross_asset ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    else:
        record = None
    if record is not None:
        return record[0], Snapshot.model_validate_json(record[1])
    if snapshot_id and snapshot_id != "empty":
        raise LookupError("Unknown cross-asset snapshot.")
    return "empty", Snapshot()


def load(snapshot_id: str | None = None) -> tuple[str, Snapshot]:
    """Read a pinned revision or the latest snapshot without creating a new file."""
    target = path()
    if target.is_file():
        with closing(
            sqlite3.connect(f"{target.resolve().as_uri()}?mode=ro", uri=True)
        ) as connection:
            return _read(connection, snapshot_id)
    if snapshot_id and snapshot_id != "empty":
        raise LookupError("Unknown cross-asset snapshot.")
    return "empty", Snapshot()


def update(
    *,
    series: dict[Series, DataSeries] | None = None,
    events: dict[Family, list[Event]] | None = None,
    scheduled: dict[Family, list[ScheduledRelease]] | None = None,
    merge: bool = False,
) -> str:
    """Replace supplied series/catalogues in one transaction and keep old revisions addressable."""
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(target)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("CREATE TABLE IF NOT EXISTS cross_asset (id TEXT UNIQUE, payload TEXT)")
        current_id, snapshot = _read(connection, None)
        for key, data in (series or {}).items():
            prior = snapshot.series.get(key)
            if merge and prior:
                data = data.model_copy(
                    update={"values": prior.values | data.values, "times": prior.times | data.times}
                )
            if prior and prior.model_copy(update={"retrieved_at": data.retrieved_at}) == data:
                continue
            snapshot.series[key] = data
        for family, records in (events or {}).items():
            if merge:
                latest = {row.source_url: row for row in snapshot.events.get(family, [])}
                latest.update({row.source_url: row for row in records})
                records = sorted(latest.values(), key=lambda row: row.released_at)
            snapshot.events[family] = records
        snapshot.scheduled.update(scheduled or {})
        payload = json.dumps(
            snapshot.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        )
        result = sha256(payload.encode()).hexdigest()
        if result != current_id:
            # Replace moves an identical prior revision to the current position.
            connection.execute(
                "INSERT OR REPLACE INTO cross_asset VALUES (?, ?)", (result, payload)
            )
        return result


def _treasury_year(
    client: httpx.Client, year: int, *, through: date | None = None
) -> dict[date, tuple[float | None, float | None]]:
    response = client.get(
        TREASURY, params={"data": "daily_treasury_yield_curve", "field_tdr_date_value": year}
    )
    response.raise_for_status()
    if b"<!doctype" in response.content.lower() or len(response.content) > 2_000_000:
        raise ValueError("Unexpected Treasury XML response.")
    root = ElementTree.fromstring(response.content)  # noqa: S314 — fixed HTTPS origin; DTDs rejected above
    rows: dict[date, tuple[float | None, float | None]] = {}
    for row in root.findall(".//{*}properties"):
        raw = row.findtext("{*}NEW_DATE")
        if raw is None:
            raise ValueError("Missing Treasury observation date.")
        day = date.fromisoformat(raw[:10])
        first = row.findtext("{*}BC_2YEAR")
        last = row.findtext("{*}BC_10YEAR")
        if day.year != year or day in rows:
            raise ValueError(f"Unexpected Treasury observation date {day}.")
        rows[day] = (float(first) if first else None, float(last) if last else None)
    if through is not None:
        rows = {day: pair for day, pair in rows.items() if day <= through}
    minimum = 235 if through is None else max(1, (through.timetuple().tm_yday - 10) * 3 // 5)
    if len(rows) < minimum or any(
        not isfinite(value) for pair in rows.values() for value in pair if value is not None
    ):
        raise ValueError(f"Incomplete or invalid Treasury calendar for {year}.")
    return rows


def treasury_series(
    quotes: dict[date, tuple[float | None, float | None]], retrieved_at: datetime
) -> dict[Series, DataSeries]:
    """Build both Treasury tenors and their spread from matched daily quotes."""
    return {
        key: DataSeries(
            source="US Treasury, Daily Treasury Par Yield Curve Rates",
            source_url=TREASURY,
            retrieved_at=retrieved_at,
            display_inputs=True,
            values={
                day: pair[index] if index < 2 else _spread(pair) for day, pair in quotes.items()
            },
        )
        for index, key in enumerate((Series.US2Y, Series.US10Y, Series.CURVE))
    }


def _brent(client: httpx.Client) -> DataSeries:
    response = client.get(BRENT)
    response.raise_for_status()
    page = BeautifulSoup(response.content, "html.parser")
    values: dict[date, float | None] = {}
    for row in page.find_all("tr"):
        cells = [cell.get_text(strip=True) for cell in row.find_all("td", recursive=False)]
        if len(cells) != 6 or not (
            start := re.match(r"(\d{4}) ([A-Z][a-z]{2})-\s*(\d+) to ", cells[0])
        ):
            continue
        week = datetime.strptime(" ".join(start.groups()), "%Y %b %d").date()
        for offset, close in enumerate(cells[1:]):
            day = week + timedelta(days=offset)
            if day.year in YEARS and close:
                value = float(close)
                if day in values or not isfinite(value) or value <= 0:
                    raise ValueError(f"Invalid EIA Brent observation for {day}.")
                values[day] = value
    if any(sum(day.year == year for day in values) < 235 for year in YEARS):
        raise ValueError("Incomplete EIA Brent history.")
    return DataSeries(
        source="US Energy Information Administration, Europe Brent Spot Price FOB",
        source_url=BRENT,
        retrieved_at=datetime.now(UTC),
        display_inputs=True,
        values=values,
    )


def fetch_public(group: str) -> dict[Series, DataSeries]:
    """Backfill official Treasury, EIA and H.10 observations for 2021 through 2025."""
    result: dict[Series, DataSeries] = {}
    try:
        with httpx.Client(timeout=20, follow_redirects=True) as client:
            if group in {"all", "treasury"}:
                with ThreadPoolExecutor(max_workers=5) as pool:
                    years = list(pool.map(lambda year: _treasury_year(client, year), YEARS))
                quotes = {day: pair for year in years for day, pair in year.items()}
                result.update(treasury_series(quotes, datetime.now(UTC)))
            if group in {"all", "brent"}:
                result[Series.BRENT] = _brent(client)
            if group in {"all", "fx"}:
                result[Series.USDINR_NY] = _new_york_fx(client)
            if group in {"all", "filings"}:
                result.update(_ares_filings())
            if group in {"all", "credit"}:
                result[Series.HY_CMDI] = _credit_distress(client)
    except (httpx.HTTPError, ElementTree.ParseError, BadZipFile) as exc:
        raise ValueError(
            "The official data source could not be read. Existing history is still available."
        ) from exc
    return result


def _spread(pair: tuple[float | None, float | None]) -> float | None:
    first, last = pair
    return last - first if first is not None and last is not None else None


def _new_york_fx(client: httpx.Client) -> DataSeries:
    response = client.get(
        FX_CSV, params={"id": "DEXINUS", "cosd": "2021-01-01", "coed": "2025-12-31"}
    )
    response.raise_for_status()
    values: dict[date, float | None] = {}
    for row in csv.DictReader(response.text.splitlines()):
        datum = row.get("DEXINUS", "")
        if datum in {"", "."}:
            continue
        day = date.fromisoformat(row["observation_date"])
        value = float(datum)
        if day.year not in YEARS or day in values or not isfinite(value) or value <= 0:
            raise ValueError(f"Invalid H.10 rate for {day}.")
        values[day] = value
    if any(sum(day.year == year for day in values) < 235 for year in YEARS):
        raise ValueError("Incomplete H.10 exchange rate history.")
    return DataSeries(
        source="Federal Reserve Board H.10 via FRED (DEXINUS)",
        source_url=FX_ORIGIN,
        retrieved_at=datetime.now(UTC),
        display_inputs=True,
        values=values,
    )


def _ares_filings() -> dict[Series, DataSeries]:
    content = files("sentinel.research").joinpath("filings.csv").read_text(encoding="utf-8")
    rows = list(csv.DictReader(content.splitlines()))
    return {
        key: DataSeries(
            source="Ares Capital quarterly results as published",
            source_url="https://arcc.ares.com/",
            retrieved_at=datetime.now(UTC),
            display_inputs=True,
            values={
                datetime.fromisoformat(row["released_at"]).date(): float(row[column])
                for row in rows
            },
        )
        for key, column in (
            (Series.NON_ACCRUAL, "non_accrual"),
            (Series.REALIZED_PNL, "realized_pnl"),
        )
    }


def _workbook_xml(workbook: ZipFile, name: str) -> ElementTree.Element:
    if workbook.getinfo(name).file_size > 2_000_000:
        raise ValueError("Unexpected market distress workbook size.")
    content = workbook.read(name)
    if b"<!doctype" in content.lower():
        raise ValueError("Unexpected market distress XML format.")
    return ElementTree.fromstring(content)  # noqa: S314 — fixed HTTPS source; DTDs rejected above


def _credit_distress(client: httpx.Client) -> DataSeries:
    response = client.get(CMDI_DATA)
    response.raise_for_status()
    try:
        with ZipFile(BytesIO(response.content)) as workbook:
            strings = _workbook_xml(workbook, "xl/sharedStrings.xml")
            sheet = _workbook_xml(workbook, "xl/worksheets/sheet1.xml")
        rows = sheet.findall(".//{*}sheetData/{*}row")
        names = [child.findtext("{*}t") for child in strings.findall("{*}si")]
        headings = {cell.get("r"): names[int(cell.findtext("{*}v", "-1"))] for cell in rows[0]}
        if headings.get("A1") != "eow_friday" or headings.get("D1") != "HY CMDI":
            raise ValueError("Unexpected New York Fed workbook headings.")
        values: dict[date, float | None] = {}
        for row in rows[1:]:
            index = row.get("r")
            cells = {cell.get("r"): cell.findtext("{*}v") for cell in row}
            serial, value = cells.get(f"A{index}"), cells.get(f"D{index}")
            if serial is None:
                continue
            day = date(1899, 12, 30) + timedelta(days=int(serial))
            if day.year in YEARS:
                score = float(value) if value else None
                if day in values or (score is not None and (not isfinite(score) or score < 0)):
                    raise ValueError(f"Invalid high-yield distress reading for {day}.")
                values[day] = score
    except (IndexError, KeyError, TypeError) as exc:
        raise ValueError("Unexpected New York Fed workbook structure.") from exc
    if any(sum(day.year == year for day in values) < 48 for year in YEARS):
        raise ValueError("Incomplete high-yield market distress history.")
    return DataSeries(
        source="Federal Reserve Bank of New York, Corporate Bond Market Distress Index Report. "
        f"© {datetime.now(UTC).year} Federal Reserve Bank of New York. "
        "Content from the New York Fed subject to the Terms of Use at newyorkfed.org. "
        "Differences calculated by Sentinel.",
        source_url=CMDI_SOURCE,
        retrieved_at=datetime.now(UTC),
        display_inputs=True,
        values=values,
    )
