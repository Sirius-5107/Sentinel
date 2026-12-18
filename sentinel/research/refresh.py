"""Refresh published US macro releases, upcoming dates, and Treasury observations."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
from datetime import UTC, date, datetime, timedelta
from importlib.resources import files
import re
import sqlite3
from time import sleep
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup
import httpx
from pydantic import BaseModel

from sentinel.research import cross_asset as study
from sentinel.research import cross_asset_data as storage
from sentinel.research.fomc.study import ET

FED = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
BLS_ARCHIVE = "https://www.bls.gov/bls/news-release/cpi.htm"
BLS_CURRENT = "https://www.bls.gov/news.release/cpi.nr0.htm"
BLS_SCHEDULE = "https://www.bls.gov/schedule/news_release/cpi.htm"
FIRST_YEAR = 2026
_FED_LINK = re.compile(r"/newsevents/pressreleases/monetary(\d{8})a\.htm")
_CPI_LINK = re.compile(r"/news\.release/archives/cpi_(\d{8})\.htm")
_TIME = r"(\d{1,2}:\d{2})\s*([ap])\.m\."


class SourceState(BaseModel):
    """Latest refresh attempt and most recent successful fetch for a source."""

    source: str
    attempted_at: datetime
    succeeded_at: datetime | None
    error: str | None


class Overview(BaseModel):
    """Calendar and source status for the research dashboard."""

    years: list[int]
    upcoming: list[study.ScheduledRelease]
    sources: dict[str, SourceState]
    latest: dict[str, date | None]


def _states(connection: sqlite3.Connection) -> dict[str, SourceState]:
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='market_refresh'").fetchone():
        return {}
    return {
        row[0]: SourceState.model_validate_json(row[1])
        for row in connection.execute("SELECT source, payload FROM market_refresh")
    }


def states() -> dict[str, SourceState]:
    """Read source health independently of pinned study inputs."""
    path = storage.path()
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        return _states(connection)


def overview() -> Overview:
    """Read the local calendar, observed coverage, and refresh status."""
    _, snapshot = storage.load()
    now = datetime.now(UTC)
    catalogues = {family: study.events(snapshot, family) for family in study.Family}
    upcoming = []
    for family, rows in snapshot.scheduled.items():
        published = {row.released_at.astimezone(ET).date() for row in catalogues[family]}
        upcoming.extend(
            row
            for row in rows
            if row.day >= now.astimezone(ET).date()
            and row.day not in published
            and (row.scheduled_at is None or row.scheduled_at >= now)
        )
    treasury = snapshot.series.get(study.Series.CURVE)
    return Overview(
        years=sorted(
            {row.released_at.astimezone(ET).year for rows in catalogues.values() for row in rows},
            reverse=True,
        ),
        upcoming=sorted(upcoming, key=lambda row: row.day),
        sources=states(),
        latest={
            "treasury": max(
                (day for day, value in treasury.values.items() if value is not None), default=None
            )
            if treasury
            else None,
            "fomc": max(
                (row.released_at.date() for row in catalogues[study.Family.FOMC]), default=None
            ),
            "cpi-releases": max(
                (row.released_at.date() for row in catalogues[study.Family.CPI]), default=None
            ),
            "cpi-schedule": max(
                (row.day for row in snapshot.scheduled.get(study.Family.CPI, [])), default=None
            ),
        },
    )


def _record(source: str, stamp: datetime, error: str | None) -> SourceState:
    path = storage.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        prior = _states(connection).get(source)
        if prior and prior.attempted_at > stamp:
            return prior
        state = SourceState(
            source=source,
            attempted_at=stamp,
            succeeded_at=stamp if error is None else (prior.succeeded_at if prior else None),
            error=error,
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS market_refresh (source TEXT PRIMARY KEY, payload TEXT)"
        )
        connection.execute(
            "INSERT OR REPLACE INTO market_refresh VALUES (?, ?)", (source, state.model_dump_json())
        )
        return state


def _page(client: httpx.Client, url: str) -> BeautifulSoup:
    reply = client.get(url)
    reply.raise_for_status()
    return BeautifulSoup(reply.content, "html.parser")


def _release_clock(match: re.Match[str], day: date) -> datetime:
    clock = datetime.strptime(f"{match[1]} {match[2].upper()}M", "%I:%M %p").time()
    return datetime.combine(day, clock, ET)


def _fed_release(client: httpx.Client, url: str, day: date) -> study.Event:
    words = " ".join(_page(client, url).stripped_strings)
    stamp = re.search(r"For release at\s+" + _TIME + r"\s+(EDT|EST)", words, re.I)
    if stamp is None:
        raise ValueError("Missing Fed statement release time.")
    released = _release_clock(stamp, day)
    if released.tzname() != stamp[3].upper():
        raise ValueError("Fed statement timezone disagrees with the release date.")
    return study.Event(released_at=released, title="FOMC policy decision", source_url=url)


def _fed(
    client: httpx.Client, now: datetime
) -> tuple[list[study.Event], list[study.ScheduledRelease]]:
    page = _page(client, FED)
    today = now.astimezone(ET).date()
    rows: list[study.ScheduledRelease] = []
    links = {}
    for heading in page.select(".panel-heading h4"):
        match = re.fullmatch(r"(\d{4}) FOMC Meetings", heading.get_text(" ", strip=True))
        panel = heading.find_parent(class_="panel")
        if not match or panel is None or int(match[1]) < FIRST_YEAR:
            continue
        for meeting in panel.select(".fomc-meeting"):
            month = meeting.select_one(".fomc-meeting__month")
            dates = meeting.select_one(".fomc-meeting__date")
            if not month or not dates:
                continue
            days = re.fullmatch(r"(?:\d{1,2}[-\u2013])?(\d{1,2})\*?", dates.get_text(strip=True))
            if not days:  # Notation votes and unscheduled items use a different date format.
                continue
            name = month.get_text(strip=True).split("/")[-1][:3]
            day = datetime.strptime(f"{name} {days[1]} {match[1]}", "%b %d %Y").date()
            for anchor in meeting.select("a[href]"):
                href = str(anchor.get("href"))
                statement = _FED_LINK.fullmatch(href)
                if (
                    statement
                    and datetime.strptime(statement[1], "%Y%m%d").date() == day
                    and day <= today
                ):
                    links[day] = urljoin(FED, href)
                    break
            if day >= today:
                rows.append(
                    study.ScheduledRelease(day=day, title="FOMC policy decision", source_url=FED)
                )
    if not rows and not links:
        raise ValueError("The Fed calendar contains no recognized meetings.")
    with ThreadPoolExecutor(max_workers=4) as pool:
        published = list(pool.map(lambda day: _fed_release(client, links[day], day), sorted(links)))
    published = [event for event in published if event.released_at <= now]
    confirmed_days = {event.released_at.date() for event in published}
    return published, sorted(
        (row for row in rows if row.day not in confirmed_days), key=lambda row: row.day
    )


def _cpi_release(client: httpx.Client, url: str) -> study.Event:
    page = _page(client, url)
    words = " ".join(page.get_text(" ", strip=True).split())
    stamp = re.search(
        r"embargoed until " + _TIME + r"\s*\(ET\)\s+\w+,\s+(\w+ \d{1,2}, \d{4})", words, re.I
    )
    month = re.search(r"CONSUMER PRICE INDEX\s*[-\u2013\u2014]\s*([A-Z]+ \d{4})", words)
    if not stamp or not month:
        raise ValueError("Missing CPI embargo time or reference month.")
    day = datetime.strptime(stamp[3], "%B %d, %Y").date()
    archived = _CPI_LINK.fullmatch(urlsplit(url).path)
    if archived and datetime.strptime(archived[1], "%m%d%Y").date() != day:
        raise ValueError("The CPI archive filename disagrees with the release date.")
    headline = re.search(
        r"Over the last 12 months, the all items index "
        r"(increased|rose|decreased|fell) (\d+\.\d+) percent",
        words,
        re.I,
    )
    detail = ""
    if headline:
        direction = "-" if headline[1].lower() in {"decreased", "fell"} else "+"
        detail = f"First-published CPI-U, 12-month change: {direction}{headline[2]}%"
    # Use one stable key when the current edition rotates into the archive.
    stable = urljoin(BLS_ARCHIVE, f"/news.release/archives/cpi_{day:%m%d%Y}.htm")
    return study.Event(
        released_at=_release_clock(stamp, day),
        title=f"{month[1].title()} Consumer Price Index",
        source_url=stable,
        detail=detail,
    )


def _cpi(client: httpx.Client, now: datetime) -> list[study.Event]:
    archive = _page(client, BLS_ARCHIVE)
    prior = {
        row.source_url for row in storage.load()[1].events.get(study.Family.CPI, []) if row.detail
    }
    links = []
    for anchor in archive.select("a[href]"):
        link = str(anchor.get("href"))
        parsed = _CPI_LINK.fullmatch(urlsplit(link).path)
        if parsed and int(parsed[1][-4:]) >= FIRST_YEAR:
            canonical = urljoin(BLS_ARCHIVE, parsed[0])
            if canonical not in prior:
                links.append(canonical)
    with ThreadPoolExecutor(max_workers=3) as pool:
        rows = list(
            pool.map(lambda url: _cpi_release(client, url), dict.fromkeys([*links, BLS_CURRENT]))
        )
    return [event for event in rows if event.released_at <= now]


def _cpi_schedule(client: httpx.Client, now: datetime) -> list[study.ScheduledRelease]:
    upcoming: list[study.ScheduledRelease] = []
    recognized = 0
    for row in _page(client, BLS_SCHEDULE).select("tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]
        if len(cells) < 3 or not re.fullmatch(r"[A-Za-z]+ \d{4}", cells[0]):
            continue
        month, day, clock = cells[:3]
        m = re.fullmatch(r"([A-Za-z]+)\.?\s+(\d{1,2}),\s+(\d{4})", day)
        if not m:
            raise ValueError("Unexpected CPI schedule date.")
        release_day = datetime.strptime(f"{m[1][:3]} {m[2]} {m[3]}", "%b %d %Y").date()
        timestamp = datetime.combine(release_day, datetime.strptime(clock, "%I:%M %p").time(), ET)
        recognized += 1
        if timestamp >= now:
            upcoming.append(
                study.ScheduledRelease(
                    day=release_day,
                    title=f"{month} CPI",
                    source_url=BLS_SCHEDULE,
                    scheduled_at=timestamp,
                )
            )
    if not recognized:
        raise ValueError("The BLS calendar contains no recognized releases.")
    return upcoming


def _treasury(client: httpx.Client, now: datetime) -> dict[study.Series, study.DataSeries]:
    today = now.astimezone(ET).date()
    # Daily final readings are fetched through the prior New York date.
    cutoff = today - timedelta(days=1)
    existing = storage.load()[1].series.get(study.Series.US2Y)
    last = (
        max(existing.values, default=date(FIRST_YEAR, 1, 1)) if existing else date(FIRST_YEAR, 1, 1)
    )
    quotes = {}
    for year in range(max(FIRST_YEAR, min(last.year, cutoff.year)), cutoff.year + 1):
        through = cutoff if year == cutoff.year else None
        if through and through.timetuple().tm_yday < 5 and through.weekday() >= 5:
            continue
        quotes.update(storage._treasury_year(client, year, through=through))
    return storage.treasury_series(quotes, now) if quotes else {}


def _seed_cpi(source: str, now: datetime) -> None:
    _, snapshot = storage.load()
    family = study.Family.CPI
    if source == "cpi-releases":
        filename = files("sentinel.research").joinpath("cpi_2026_seed.csv")
        existing = {row.source_url for row in snapshot.events.get(family, [])}
        rows = [
            study.Event.model_validate(row)
            for row in csv.DictReader(filename.read_text(encoding="utf-8").splitlines())
        ]
        missing = [row for row in rows if row.source_url not in existing and row.released_at <= now]
        if missing:
            storage.update(events={family: missing}, merge=True)
    if source == "cpi-schedule" and family not in snapshot.scheduled:
        filename = files("sentinel.research").joinpath("cpi_schedule_seed.csv")
        planned = [
            study.ScheduledRelease.model_validate(row)
            for row in csv.DictReader(filename.read_text(encoding="utf-8").splitlines())
        ]
        storage.update(scheduled={family: planned}, merge=True)


def refresh(now: datetime | None = None) -> dict[str, SourceState]:
    """Update accessible feeds independently, preserving the previous snapshot on failure."""
    stamp = now or datetime.now(UTC)

    def run(source: str, client: httpx.Client) -> SourceState:
        error = "Refresh did not finish."
        for attempt in range(2):
            try:
                if source == "treasury":
                    storage.update(series=_treasury(client, stamp), merge=True)
                elif source == "fomc":
                    released, planned = _fed(client, stamp)
                    storage.update(
                        events={study.Family.FOMC: released},
                        scheduled={study.Family.FOMC: planned},
                        merge=True,
                    )
                elif source == "cpi-releases":
                    storage.update(events={study.Family.CPI: _cpi(client, stamp)}, merge=True)
                else:
                    storage.update(
                        scheduled={study.Family.CPI: _cpi_schedule(client, stamp)}, merge=True
                    )
                return _record(source, stamp, None)
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                error = f"Source HTTP {code}"
                if code != 429 and code < 500:
                    break
            except httpx.RequestError:
                error = "Source connection failed or timed out"
            except (ValueError, ElementTree.ParseError) as exc:
                error = str(exc)
                break
            if attempt == 0:
                sleep(2)
        _seed_cpi(source, stamp)
        return _record(source, stamp, error)

    sources = ("treasury", "fomc", "cpi-releases", "cpi-schedule")
    with (
        httpx.Client(timeout=10, follow_redirects=True) as client,
        ThreadPoolExecutor(max_workers=4) as pool,
    ):
        return dict(
            zip(sources, pool.map(lambda source: run(source, client), sources), strict=True)
        )
