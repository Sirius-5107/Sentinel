from collections import Counter
import csv
from datetime import UTC, date, datetime
from io import StringIO
from itertools import pairwise

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy.orm import sessionmaker
from typer.testing import CliRunner

from sentinel.api.app import create_app
from sentinel.cli import app
from sentinel.research.fomc import prices, twelve_data
from sentinel.research.fomc.study import (
    PRICE_END,
    PRICE_START,
    Dataset,
    Horizon,
    Ticker,
    calculate,
    manifest,
    sessions,
)


def test_manifest_and_independent_session_examples():
    _, meetings = manifest()
    assert Counter(row.released_et.year for row in meetings) == dict.fromkeys(range(2021, 2026), 8)
    assert len({row.statement_url for row in meetings}) == 40
    assert all(row.released_et == row.released_utc for row in meetings)
    examples = [
        ("2021-01-27", 19, "2021-01-26", "2021-01-28", "2021-02-03"),
        ("2023-06-14", 18, "2023-06-13", "2023-06-15", "2023-06-22"),
        ("2025-09-17", 18, "2025-09-16", "2025-09-18", "2025-09-24"),
    ]
    for release, hour, prior, first, fifth in examples:
        meeting = next(row for row in meetings if str(row.released_et.date()) == release)
        assert meeting.released_utc == datetime.fromisoformat(f"{release}T{hour}:00:00+00:00")
        assert sessions().window(meeting.released_utc, Horizon.RELEASE) == tuple(
            map(date.fromisoformat, (prior, release))
        )
        assert sessions().window(meeting.released_utc, Horizon.FULL_1) == tuple(
            map(date.fromisoformat, (release, first))
        )
        assert sessions().window(meeting.released_utc, Horizon.FULL_5) == tuple(
            map(date.fromisoformat, (release, fifth))
        )


def test_release_on_early_close_at_close_and_at_open():
    early_close = datetime(2024, 11, 29, 18, tzinfo=UTC)
    friday = date(2024, 11, 29)
    monday = date(2024, 12, 2)
    assert sessions().window(early_close, Horizon.RELEASE) == (friday, monday)
    assert sessions().window(early_close, Horizon.FULL_1) == (friday, monday)
    assert sessions().window(early_close.replace(hour=17), Horizon.RELEASE) == (
        date(2024, 11, 27),
        friday,
    )
    assert sessions().window(datetime(2024, 12, 2, 14, 30, tzinfo=UTC), Horizon.FULL_1) == (
        monday,
        date(2024, 12, 3),
    )


def test_known_return_missing_endpoint_and_benchmark_exclusion(tmp_path):
    day = "2021-01-27"
    end = "2021-01-28"
    records = [
        {"ticker": ticker, "session": session, "adjusted_close": str(close)}
        for ticker, series in {
            "QQQ": [(day, 100), (end, 103)],
            "SPY": [(day, 100), (end, 101)],
            "SHY": [(day, 86)],
            "TLT": [(day, 99), ("2021-01-29", 104)],
        }.items()
        for session, close in series
    ]
    path = tmp_path / "db.sqlite3"
    first = prices.activate(path, prices.validate(records), "Reference A", False)
    report = calculate(
        Ticker.QQQ, Horizon.FULL_1, 2021, Dataset.HISTORICAL, prices.load(path, Dataset.HISTORICAL)
    )
    row = report.rows[0]
    assert row.return_pct == pytest.approx(3)
    assert row.spy_return_pct == pytest.approx(1)
    assert row.excess_vs_spy_pp == pytest.approx(2)
    assert row.baseline_close is None
    assert report.included == 1 and report.eligible == 8 and report.q1_pct is None
    assert report.rows[1].exclusion is not None
    rates = calculate(
        Ticker.TLT, Horizon.FULL_1, 2021, Dataset.HISTORICAL, prices.load(path, Dataset.HISTORICAL)
    )
    assert rates.rows[0].exclusion == "Missing TLT adjusted close for 2021-01-28."
    records.pop(3)
    second = prices.activate(path, prices.validate(records), "Reference B", True)
    updated = calculate(
        Ticker.QQQ, Horizon.FULL_1, 2021, Dataset.HISTORICAL, prices.load(path, Dataset.HISTORICAL)
    )
    assert updated.rows[0].return_pct == pytest.approx(3)
    assert updated.rows[0].benchmark_exclusion == "Missing SPY adjusted close for 2021-01-28."
    assert updated.rows[0].baseline_close == 100
    assert prices.activate(path, prices.validate(records), "Reference B", True) == second
    prior = prices.load(path, Dataset.HISTORICAL, first.id)
    assert prior is not None and prior.info == first
    with pytest.raises(ValueError, match="Duplicate close"):
        prices.validate([*records, records[0]])


def test_cli_import_failure_keeps_active_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "quant.sqlite3"
    monkeypatch.setenv("SENTINEL_QUANT_DB", str(path))
    file = tmp_path / "prices.csv"
    content = "ticker,session,adjusted_close\n" + "".join(
        f"{ticker},2021-01-27,100\n" for ticker in Ticker
    )
    file.write_text(content, encoding="utf-8")
    runner = CliRunner()
    args = ["quant", "import-prices", str(file), "--source", "Test CSV", "--local-use-permitted"]
    assert runner.invoke(app, args).exit_code == 0
    active = prices.load(path, Dataset.HISTORICAL)
    file.write_text(content + "SPY,2021-01-27,101\n", encoding="utf-8")
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert "Duplicate close" in result.output
    assert active == prices.load(path, Dataset.HISTORICAL)


def test_api_browser_and_cli_export_same_filtered_pinned_data(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_QUANT_DB", str(tmp_path / "absent.sqlite3"))
    monkeypatch.setenv("SENTINEL_DASHBOARD_DB", str(tmp_path / "brief.sqlite3"))
    with TestClient(create_app(api_key="local-test", session_factory=sessionmaker())) as client:
        url = "/api/v1/quant/fomc"
        assert client.get(url).status_code == 401
        assert client.get("/dashboard/quant").status_code == 401
        auth = ("test", "local-test")
        assert client.get("/dashboard/quant", auth=auth).status_code == 200
        headers = {"X-API-Key": "local-test"}
        missing = client.get(url, headers=headers)
        assert missing.json()["included"] == 0 and missing.json()["eligible"] == 40
        assert client.get(url, headers=headers, params={"year": 2026}).status_code == 422
        assert client.get(url, headers=headers, params={"snapshot_id": "absent"}).status_code == 404
        query = {"dataset": "demo", "ticker": "QQQ", "horizon": "full-5", "year": "2024"}
        result = client.get(url, params=query, headers=headers)
        assert result.headers["cache-control"] == "no-store"
        report = result.json()
        assert report["prices"]["synthetic"] and report["included"] == 8
        browser = client.get("/dashboard/quant/study", params=query, auth=auth)
        assert browser.headers["cache-control"] == "no-store" and browser.json() == report
        query["snapshot_id"] = report["prices"]["id"]
        exported = client.get(f"{url}.csv", params=query, headers=headers)
        csv_rows = list(csv.DictReader(StringIO(exported.text)))
        assert len(csv_rows) == len(report["rows"])
        assert [float(row["return_pct"]) for row in csv_rows] == [
            row["return_pct"] for row in report["rows"]
        ]
        assert all(row["dataset"] == "demo" for row in csv_rows)
        cli = CliRunner().invoke(
            app,
            [
                "quant",
                "fomc",
                "--demo",
                "--ticker",
                "QQQ",
                "--horizon",
                "full-5",
                "--year",
                "2024",
                "--csv",
            ],
        )
        assert cli.exit_code == 0
        assert list(csv.DictReader(StringIO(cli.output))) == csv_rows


def test_provider_rejects_split_only_feed_and_missing_coverage():
    expected = [day for day in sessions().days if PRICE_START <= day <= PRICE_END]
    start, end = next(pairwise(expected))
    references = {ticker: {start: 100.0, end: 101.0} for ticker in Ticker}
    mode = "valid"

    def data(request):
        ticker = request.url.params["symbol"]
        adjust = request.url.params["adjust"]
        assert "apikey" not in request.url.params
        days = expected[:-1] if mode == "partial" else expected
        endpoint = "101" if adjust == "all" and mode != "split-only" else "100"
        return httpx.Response(
            200,
            json={
                "meta": {"symbol": ticker, "currency": "USD"},
                "values": [
                    {"datetime": day.isoformat(), "close": endpoint if day == end else "100"}
                    for day in days
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(data)) as client:
        assert twelve_data.fetch(client, references)[Ticker.SHY][end] == 101
        mode = "split-only"
        with pytest.raises(ValueError, match="Could not verify"):
            twelve_data.fetch(client, references)
        mode = "partial"
        with pytest.raises(ValueError, match="missing 1 SPY sessions"):
            twelve_data.fetch(client, references)
