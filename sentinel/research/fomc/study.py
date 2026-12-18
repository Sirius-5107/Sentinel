"""Calculate descriptive close-to-close returns for scheduled FOMC releases."""

from __future__ import annotations

from bisect import bisect_right
import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from functools import cache
from hashlib import sha256
from importlib.metadata import version
from importlib.resources import files
from io import StringIO
from statistics import median, quantiles
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
from pydantic import BaseModel

ET = ZoneInfo("America/New_York")
YEARS = range(2021, 2026)
PRICE_START = date(2021, 1, 1)
PRICE_END = date(2025, 12, 31)


class Ticker(StrEnum):
    """ETF universe for the fixed study."""

    SPY = "SPY"
    QQQ = "QQQ"
    SHY = "SHY"
    TLT = "TLT"


class Horizon(StrEnum):
    """Close-to-close windows anchored on an official release time."""

    RELEASE = "release"
    FULL_1 = "full-1"
    FULL_5 = "full-5"


class Dataset(StrEnum):
    """Select historical prices or a labeled synthetic example."""

    HISTORICAL = "historical"
    DEMO = "demo"


@dataclass(frozen=True)
class Meeting:
    """Verified Fed release and its source."""

    released_et: datetime
    released_utc: datetime
    statement_url: str


@dataclass(frozen=True)
class Sessions:
    """Regular US trading sessions with opening and closing instants."""

    days: tuple[date, ...]
    opens: tuple[datetime, ...]
    closes: tuple[datetime, ...]

    def window(self, release: datetime, horizon: Horizon) -> tuple[date, date]:
        """Find the baseline and endpoint without skipping any missing price bars."""
        if release.utcoffset() is None:
            raise ValueError("Release must include a timezone.")
        if horizon == Horizon.RELEASE:
            start = end = bisect_right(self.closes, release)
        else:
            start = bisect_right(self.opens, release)
            end = start + (4 if horizon == Horizon.FULL_5 else 0)
        if start == 0 or end >= len(self.days):
            raise ValueError("Session calendar does not cover the full return window.")
        return self.days[start - 1], self.days[end]


CALENDAR_VERSION = f"XNYS / exchange-calendars {version('exchange-calendars')}"


@cache
def sessions() -> Sessions:
    """Use the XNYS calendar as the regular-session proxy for the ETF universe."""
    calendar = xcals.get_calendar("XNYS", start="2020-12-01", end="2026-01-31")
    return Sessions(
        days=tuple(stamp.date() for stamp in calendar.sessions),
        opens=tuple(stamp.to_pydatetime() for stamp in calendar.schedule["open"]),
        closes=tuple(stamp.to_pydatetime() for stamp in calendar.schedule["close"]),
    )


@cache
def manifest() -> tuple[str, tuple[Meeting, ...]]:
    """Load the bundled 2021-2025 scheduled policy statements and content hash."""
    content = files(__package__).joinpath("events.csv").read_bytes()
    rows = csv.DictReader(StringIO(content.decode("utf-8")))
    meetings = tuple(
        Meeting(
            datetime.fromisoformat(row["released_et"]).astimezone(ET),
            datetime.fromisoformat(row["released_utc"]).astimezone(UTC),
            row["statement_url"],
        )
        for row in rows
    )
    return sha256(content).hexdigest(), meetings


class PriceInfo(BaseModel):
    """Timestamp, provenance, and permitted display for a pinned price snapshot."""

    id: str
    source: str
    retrieved_at: datetime | None
    adjustment: str
    show_closes: bool
    synthetic: bool = False


type Prices = dict[Ticker, dict[date, float]]


@dataclass(frozen=True)
class Snapshot:
    """One consistently adjusted dataset for all four ETFs."""

    info: PriceInfo
    prices: Prices


class Observation(BaseModel):
    """One meeting's result and the inputs or exclusion that explain it."""

    released_et: datetime
    released_utc: datetime
    statement_url: str
    baseline_session: date
    end_session: date
    baseline_close: float | None
    end_close: float | None
    return_pct: float | None
    spy_return_pct: float | None = None
    excess_vs_spy_pp: float | None = None
    benchmark_exclusion: str | None = None
    exclusion: str | None = None


class Study(BaseModel):
    """The filtered study shared by the CLI, API, and dashboard."""

    ticker: Ticker
    horizon: Horizon
    year: int | None
    dataset: Dataset
    prices: PriceInfo | None
    manifest_sha256: str
    calendar: str = CALENDAR_VERSION
    included: int
    eligible: int
    median_pct: float | None
    q1_pct: float | None
    q3_pct: float | None
    rows: list[Observation]


def _missing(ticker: Ticker, dates: tuple[date, date], closes: tuple[float | None, ...]) -> str:
    missing = ", ".join(
        day.isoformat() for day, close in zip(dates, closes, strict=True) if close is None
    )
    return f"Missing {ticker} adjusted close for {missing}."


def _observation(
    meeting: Meeting, ticker: Ticker, horizon: Horizon, snapshot: Snapshot | None
) -> Observation:
    baseline, end = sessions().window(meeting.released_utc, horizon)
    dates = (baseline, end)
    series = snapshot.prices[ticker] if snapshot else {}
    first, last = series.get(baseline), series.get(end)
    show_closes = snapshot is not None and snapshot.info.show_closes
    row = Observation(
        released_et=meeting.released_et,
        released_utc=meeting.released_utc,
        statement_url=meeting.statement_url,
        baseline_session=baseline,
        end_session=end,
        baseline_close=first if show_closes else None,
        end_close=last if show_closes else None,
        return_pct=None,
    )
    if snapshot is None:
        row.exclusion = "No historical price snapshot has been imported."
    elif first is None or last is None:
        row.exclusion = _missing(ticker, dates, (first, last))
    else:
        row.return_pct = (last / first - 1) * 100
        if ticker == Ticker.QQQ:
            spy = snapshot.prices[Ticker.SPY]
            spy_first, spy_last = spy.get(baseline), spy.get(end)
            if spy_first is None or spy_last is None:
                row.benchmark_exclusion = _missing(Ticker.SPY, dates, (spy_first, spy_last))
            else:
                row.spy_return_pct = (spy_last / spy_first - 1) * 100
                row.excess_vs_spy_pp = row.return_pct - row.spy_return_pct
    return row


def calculate(
    ticker: Ticker,
    horizon: Horizon,
    year: int | None,
    dataset: Dataset,
    snapshot: Snapshot | None,
) -> Study:
    """Measure observations and inclusive quartiles for the selected meeting cohort."""
    manifest_hash, meetings = manifest()
    rows = [
        _observation(meeting, ticker, horizon, snapshot)
        for meeting in meetings
        if year is None or meeting.released_et.year == year
    ]
    values = [row.return_pct for row in rows if row.return_pct is not None]
    quartiles = quantiles(values, method="inclusive") if len(values) >= 2 else None
    return Study(
        ticker=ticker,
        horizon=horizon,
        year=year,
        dataset=dataset,
        prices=snapshot.info if snapshot else None,
        manifest_sha256=manifest_hash,
        included=len(values),
        eligible=len(rows),
        median_pct=median(values) if values else None,
        q1_pct=quartiles[0] if quartiles else None,
        q3_pct=quartiles[2] if quartiles else None,
        rows=rows,
    )


def as_csv(report: Study) -> str:
    """Export every filtered meeting with its window, provenance, and exclusions."""
    output = StringIO(newline="")
    fields = ["dataset", "snapshot_id", "manifest_sha256", "calendar", "ticker", "horizon"]
    writer = csv.DictWriter(
        output, fieldnames=[*fields, *Observation.model_fields], lineterminator="\n"
    )
    writer.writeheader()
    for row in report.rows:
        writer.writerow(
            {
                "dataset": report.dataset,
                "snapshot_id": report.prices.id if report.prices else "",
                "manifest_sha256": report.manifest_sha256,
                "calendar": report.calendar,
                "ticker": report.ticker,
                "horizon": report.horizon,
                **row.model_dump(mode="json"),
            }
        )
    return output.getvalue()
