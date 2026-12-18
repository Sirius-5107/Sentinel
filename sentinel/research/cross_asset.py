"""Measure release-window changes using each market's native observations."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
import csv
from dataclasses import dataclass
from datetime import date, datetime, time
from enum import StrEnum
from functools import cache
from hashlib import sha256
from importlib.resources import files
from io import StringIO
from statistics import median
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from sentinel.research.fomc.study import ET, manifest, sessions

IST = ZoneInfo("Asia/Kolkata")


class View(StrEnum):
    """Market views in their dashboard order."""

    RATES = "rates"
    INDIA = "india"
    AI = "ai"
    CREDIT = "credit"


class Family(StrEnum):
    """Event catalogues with distinct source and timing rules."""

    FOMC = "fomc"
    CPI = "cpi"
    RBI = "rbi"
    EARNINGS = "earnings"
    FILINGS = "filings"


class Unit(StrEnum):
    """Units of change displayed on the dashboard and in the CSV."""

    PERCENT = "%"
    BASIS_POINTS = "bp"
    PERCENTAGE_POINTS = "pp"
    USD_MILLIONS = "USD m"
    INDEX_POINTS = "index pts"


class Series(StrEnum):
    """Supported market and fundamental series."""

    US2Y = "us2y"
    US10Y = "us10y"
    CURVE = "2s10s"
    USDINR = "usdinr"
    USDINR_NY = "usdinr-ny"
    NIFTY = "nifty50"
    BRENT = "brent"
    NVDA = "nvda"
    SOXX = "soxx"
    QQQ = "qqq"
    HY = "hy-oas"
    HY_CMDI = "hy-cmdi"
    BDC = "bdc"
    NON_ACCRUAL = "non-accrual"
    REALIZED_PNL = "realized-pnl"


@dataclass(frozen=True)
class Instrument:
    """Native observation convention and calculation unit."""

    title: str
    unit: Unit
    input_unit: str
    convention: str
    zone: ZoneInfo | None = None
    start: time | None = None
    end: time | None = None
    xnys: bool = False
    disclosures: bool = False
    date_zone: ZoneInfo = ET


_TREASURY = "Daily Treasury par yield; approximately 15:30 New York quotation"
_US_CLOSE = "USD adjusted close; XNYS regular session calendar"
INSTRUMENTS = {
    Series.US2Y: Instrument(
        "US 2-year yield", Unit.BASIS_POINTS, "% yield", _TREASURY, ET, time(15, 30), time(15, 30)
    ),
    Series.US10Y: Instrument(
        "US 10-year yield", Unit.BASIS_POINTS, "% yield", _TREASURY, ET, time(15, 30), time(15, 30)
    ),
    Series.CURVE: Instrument(
        "US 10Y minus 2Y", Unit.BASIS_POINTS, "% spread", _TREASURY, ET, time(15, 30), time(15, 30)
    ),
    Series.USDINR: Instrument(
        "USD/INR Mumbai fixing",
        Unit.PERCENT,
        "INR per USD",
        "FBIL reference fixing; positive change means rupee weakness",
        IST,
        time(11, 30),
        time(12, 30),
    ),
    Series.USDINR_NY: Instrument(
        "USD/INR New York noon",
        Unit.PERCENT,
        "INR per USD",
        "Federal Reserve H.10 New York noon rate; positive change means rupee weakness",
        ET,
        time(12),
        time(12),
    ),
    Series.NIFTY: Instrument(
        "Nifty 50 Total Return",
        Unit.PERCENT,
        "INR index points",
        "NSE total-return index at the regular local session close",
        IST,
        time(15, 30),
        time(15, 30),
    ),
    Series.BRENT: Instrument(
        "Brent spot",
        Unit.PERCENT,
        "USD/barrel",
        "EIA daily spot assessment; span uses days strictly before and after the release date",
        date_zone=ZoneInfo("Europe/London"),
    ),
    Series.NVDA: Instrument("NVIDIA", Unit.PERCENT, "USD adjusted close", _US_CLOSE, ET, xnys=True),
    Series.SOXX: Instrument(
        "SOXX semiconductors", Unit.PERCENT, "USD adjusted close", _US_CLOSE, ET, xnys=True
    ),
    Series.QQQ: Instrument(
        "QQQ Nasdaq-100", Unit.PERCENT, "USD adjusted close", _US_CLOSE, ET, xnys=True
    ),
    Series.HY: Instrument(
        "US high-yield spread",
        Unit.BASIS_POINTS,
        "% spread",
        "Daily option-adjusted spread; adjacent dated observations",
    ),
    Series.HY_CMDI: Instrument(
        "High-yield Corporate Bond Market Distress Index",
        Unit.INDEX_POINTS,
        "index level",
        "Weekly observations published monthly. This comparison uses the latest available vintage.",
    ),
    Series.BDC: Instrument(
        "BDC market proxy", Unit.PERCENT, "USD adjusted close", _US_CLOSE, ET, xnys=True
    ),
    Series.NON_ACCRUAL: Instrument(
        "BDC non-accruals",
        Unit.PERCENTAGE_POINTS,
        "% at fair value",
        "As reported at publication; compares consecutive filing disclosures",
        disclosures=True,
    ),
    Series.REALIZED_PNL: Instrument(
        "BDC net realized gain or loss",
        Unit.USD_MILLIONS,
        "USD millions",
        "Quarterly GAAP aggregate, including investment, FX and tax effects where reported",
        disclosures=True,
    ),
}

VIEWS = {
    View.RATES: (Series.US2Y, Series.US10Y, Series.CURVE),
    View.INDIA: (Series.USDINR, Series.NIFTY, Series.USDINR_NY, Series.BRENT),
    View.AI: (Series.NVDA, Series.SOXX, Series.QQQ, Series.US2Y),
    View.CREDIT: (Series.HY_CMDI, Series.HY, Series.BDC, Series.NON_ACCRUAL, Series.REALIZED_PNL),
}


class Event(BaseModel):
    """A sourced release with a timezone-aware publication instant."""

    released_at: datetime
    title: str
    source_url: str
    detail: str = ""


class DataSeries(BaseModel):
    """Public provenance and a dated observation calendar with explicit gaps."""

    source: str
    source_url: str
    retrieved_at: datetime
    display_inputs: bool
    values: dict[date, float | None]
    # Only exceptional sessions/fixings need overrides; users supply local clock times.
    times: dict[date, time] = Field(default_factory=dict)


class ScheduledRelease(BaseModel):
    """An announced date, kept outside the published event study."""

    day: date
    title: str
    source_url: str
    scheduled_at: datetime | None = None


class Snapshot(BaseModel):
    """One immutable revision of the cross-asset research data."""

    series: dict[Series, DataSeries] = Field(default_factory=dict)
    events: dict[Family, list[Event]] = Field(default_factory=dict)
    scheduled: dict[Family, list[ScheduledRelease]] = Field(default_factory=dict)


class Measure(BaseModel):
    """One series' result and the evidence needed to reconcile it."""

    series: Series
    title: str
    unit: Unit
    input_unit: str
    convention: str
    source: str | None = None
    source_url: str | None = None
    retrieved_at: datetime | None = None
    baseline: date | None = None
    endpoint: date | None = None
    baseline_at: datetime | None = None
    endpoint_at: datetime | None = None
    baseline_value: float | None = None
    endpoint_value: float | None = None
    change: float | None = None
    exclusion: str | None = None


class Reaction(BaseModel):
    """A release and its independently timed market measurements."""

    event: Event
    measures: list[Measure]
    nvda_minus_soxx_pp: float | None = None


class Cohort(BaseModel):
    """Oil-direction subset with independent coverage per displayed asset."""

    label: str
    meetings: int
    samples: dict[Series, int]
    medians: dict[Series, float | None]


class Report(BaseModel):
    """Reproducible filtered study delivered by all front ends."""

    snapshot_id: str
    event_manifest_sha256: str
    view: View
    family: Family
    year: int | None
    observations: int
    coverage: dict[Series, int]
    rows: list[Reaction]
    cohorts: list[Cohort] = Field(default_factory=list)


@cache
def _bundled(family: Family) -> tuple[Event, ...]:
    if family == Family.FOMC:
        return tuple(
            Event(
                released_at=row.released_utc,
                title="FOMC policy decision",
                source_url=row.statement_url,
            )
            for row in manifest()[1]
        )
    path = files("sentinel.research").joinpath(f"{family}.csv")
    if not path.is_file():
        return ()
    return tuple(
        Event.model_validate(row)
        for row in csv.DictReader(StringIO(path.read_text(encoding="utf-8")))
    )


def events(snapshot: Snapshot, family: Family) -> list[Event]:
    """Combine bundled releases and a validated user-supplied catalogue by release time."""
    by_time = {event.released_at: event for event in _bundled(family)}
    for event in snapshot.events.get(family, []):
        by_time.setdefault(event.released_at, event)
    return sorted(by_time.values(), key=lambda item: item.released_at)


@cache
def _market_closes() -> dict[date, datetime]:
    calendar = sessions()
    return dict(zip(calendar.days, calendar.closes, strict=True))


def _clock(spec: Instrument, data: DataSeries, day: date, *, end: bool) -> datetime:
    if spec.xnys:
        return _market_closes()[day]
    clock = data.times.get(day) or (spec.end if end else spec.start)
    if clock is None or spec.zone is None:
        raise ValueError("Timed observations require a local time and zone.")
    return datetime.combine(day, clock, spec.zone)


def _window(
    event: Event, spec: Instrument, data: DataSeries, days: list[date], offset: int
) -> tuple[int, int]:
    if spec.zone is None:
        day = event.released_at.astimezone(spec.date_zone).date()
        if spec.disclosures:
            current = bisect_left(days, day)
            return current - 1, current if current < len(days) and days[current] == day else len(
                days
            )
        return bisect_left(days, day) - 1, bisect_right(days, day) + offset
    clocks = [_clock(spec, data, day, end=False) for day in days]
    closes = [_clock(spec, data, day, end=True) for day in days]
    return bisect_left(closes, event.released_at) - 1, bisect_right(
        clocks, event.released_at
    ) + offset


def _measure(event: Event, series: Series, data: DataSeries | None, offset: int) -> Measure:
    spec = INSTRUMENTS[series]
    measure = Measure(
        series=series,
        title=spec.title,
        unit=spec.unit,
        input_unit=spec.input_unit,
        convention=spec.convention,
    )
    if data is None:
        measure.exclusion = "No historical series loaded."
        return measure
    measure.source, measure.source_url = data.source, data.source_url
    measure.retrieved_at = data.retrieved_at
    days = sorted(data.values)
    before, after = _window(event, spec, data, days, offset)
    if before >= 0:
        measure.baseline = days[before]
    if after < len(days):
        measure.endpoint = days[after]
    if spec.zone is not None:
        if measure.baseline is not None:
            measure.baseline_at = _clock(spec, data, measure.baseline, end=True)
        if measure.endpoint is not None:
            measure.endpoint_at = _clock(spec, data, measure.endpoint, end=False)
    first = data.values.get(measure.baseline) if measure.baseline is not None else None
    last = data.values.get(measure.endpoint) if measure.endpoint is not None else None
    if data.display_inputs:
        measure.baseline_value, measure.endpoint_value = first, last
    if measure.baseline is None or measure.endpoint is None:
        measure.exclusion = "Series does not cover both required dates."
    elif first is None or last is None:
        measure.exclusion = "Missing observation on a required date."
    elif spec.unit == Unit.PERCENT:
        measure.change = (last / first - 1) * 100
    else:
        measure.change = round((last - first) * (100 if spec.unit == Unit.BASIS_POINTS else 1), 10)
    return measure


def _cohorts(rows: list[Reaction]) -> list[Cohort]:
    buckets: dict[str, list[Reaction]] = {"Brent rose": [], "Brent fell": []}
    for row in rows:
        brent = next(item.change for item in row.measures if item.series == Series.BRENT)
        if brent:
            buckets["Brent rose" if brent > 0 else "Brent fell"].append(row)
    cohorts = []
    for label, members in buckets.items():
        values: dict[Series, list[float]] = {
            key: [] for key in (Series.USDINR, Series.NIFTY, Series.USDINR_NY)
        }
        for row in members:
            for move in row.measures:
                if move.series in values and move.change is not None:
                    values[move.series].append(move.change)
        cohorts.append(
            Cohort(
                label=label,
                meetings=len(members),
                samples={k: len(v) for k, v in values.items()},
                medians={k: median(v) if v else None for k, v in values.items()},
            )
        )
    return cohorts


def calculate(
    snapshot_id: str,
    snapshot: Snapshot,
    view: View,
    family: Family,
    observations: int = 1,
    year: int | None = None,
) -> Report:
    """Use the prior observation and the first or fifth eligible observation after release."""
    catalogue = events(snapshot, family)
    fingerprint = "\n".join(event.model_dump_json() for event in catalogue)
    rows: list[Reaction] = []
    for event in catalogue:
        zone = IST if family == Family.RBI else ET
        if year is not None and event.released_at.astimezone(zone).year != year:
            continue
        measurements = [
            _measure(event, key, snapshot.series.get(key), observations - 1) for key in VIEWS[view]
        ]
        changes = {item.series: item.change for item in measurements}
        nvda, soxx = changes.get(Series.NVDA), changes.get(Series.SOXX)
        # Both instruments use the same XNYS calendar and requested observation count.
        excess = nvda - soxx if nvda is not None and soxx is not None else None
        rows.append(Reaction(event=event, measures=measurements, nvda_minus_soxx_pp=excess))
    return Report(
        snapshot_id=snapshot_id,
        event_manifest_sha256=sha256(fingerprint.encode()).hexdigest(),
        view=view,
        family=family,
        year=year,
        observations=observations,
        rows=rows,
        coverage={
            key: sum(
                any(item.series == key and item.change is not None for item in row.measures)
                for row in rows
            )
            for key in VIEWS[view]
        },
        cohorts=_cohorts(rows) if view == View.INDIA else [],
    )


def export(report: Report) -> str:
    """CSV for each displayed release and series, including exclusions."""
    output = StringIO(newline="")
    event_fields = [
        "snapshot_id",
        "event_manifest_sha256",
        "view",
        "family",
        "observations",
        "released_at",
        "event_title",
        "event_url",
        "nvda_minus_soxx_pp",
    ]
    writer = csv.DictWriter(
        output, fieldnames=[*event_fields, *Measure.model_fields], lineterminator="\n"
    )
    writer.writeheader()
    for row in report.rows:
        for move in row.measures:
            # Only fields with provider-entered text need Excel formula escaping.
            details = move.model_dump(mode="json")
            details["source"] = _csv_text(move.source or "")
            writer.writerow(
                {
                    "snapshot_id": report.snapshot_id,
                    "event_manifest_sha256": report.event_manifest_sha256,
                    "view": report.view,
                    "family": report.family,
                    "observations": report.observations,
                    "released_at": row.event.released_at.isoformat(),
                    "event_title": _csv_text(row.event.title),
                    "event_url": row.event.source_url,
                    "nvda_minus_soxx_pp": row.nvda_minus_soxx_pp,
                    **details,
                }
            )
    return output.getvalue()


def _csv_text(text: str) -> str:
    return f"'{text}" if text.lstrip().startswith(("=", "+", "-", "@")) else text
