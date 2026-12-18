import csv
from datetime import UTC, date, datetime
from io import StringIO
import json

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import sessionmaker
from typer.testing import CliRunner

from sentinel.api.app import create_app
from sentinel.cli import app
from sentinel.research import cross_asset as study
from sentinel.research import cross_asset_data as data
from sentinel.services.brief import _market_reactions

RELEASE = "2025-09-17"
ORIGIN = "https://example.com/data"


def _series(raw, *, display=True):
    return study.DataSeries(
        source="Independent fixture",
        source_url=ORIGIN,
        retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
        display_inputs=display,
        values={date.fromisoformat(day): value for day, value in raw.items()},
    )


def _catalogue(family=study.Family.FOMC):
    return study.events(study.Snapshot(), family)


def _select(report, day=RELEASE):
    return next(row for row in report.rows if row.event.released_at.date().isoformat() == day)


def test_official_release_catalogues_have_archived_timestamps_and_distinct_counts():
    assert len(_catalogue()) == 40
    cpi = _catalogue(study.Family.CPI)
    assert len(cpi) == 59
    assert all(event.released_at.hour == 8 and event.released_at.minute == 30 for event in cpi)
    assert all(event.detail.startswith("First-published CPI-U") for event in cpi)
    assert [row.released_at.date().isoformat() for row in cpi[-2:]] == ["2025-10-24", "2025-12-18"]
    assert len(_catalogue(study.Family.RBI)) == 6
    assert len(_catalogue(study.Family.EARNINGS)) == 4


def test_same_day_treasury_versus_next_local_session_and_dated_context():
    snapshot = study.Snapshot(
        series={
            study.Series.US2Y: _series({"2025-09-16": 3.5, RELEASE: 3.57}),
            study.Series.USDINR: _series({RELEASE: 87.0, "2025-09-18": 87.87}),
            study.Series.NIFTY: _series({RELEASE: 100, "2025-09-19": 101, "2025-09-22": None}),
            study.Series.BRENT: _series({"2025-09-16": 70, RELEASE: 200, "2025-09-18": 72}),
        }
    )
    rates = _select(study.calculate("fixture", snapshot, study.View.RATES, study.Family.FOMC))
    india = _select(study.calculate("fixture", snapshot, study.View.INDIA, study.Family.FOMC))
    treasury = rates.measures[0]
    assert treasury.change == 7 and str(treasury.endpoint) == RELEASE
    assert treasury.endpoint_at is not None
    assert treasury.endpoint_at.isoformat() == "2025-09-17T15:30:00-04:00"
    fx, equity, new_york, brent = india.measures
    assert str(fx.endpoint) == "2025-09-18" and fx.change == pytest.approx(1)
    assert str(equity.endpoint) == "2025-09-19" and equity.change == pytest.approx(1)
    assert new_york.exclusion == "No historical series loaded."
    assert brent.change == pytest.approx((72 / 70 - 1) * 100)
    assert brent.endpoint_at is None


def test_fixing_overlap_is_skipped_and_explicit_gap_is_not():
    family = study.Family.RBI
    snapshot = study.Snapshot(
        series={
            study.Series.USDINR: _series(
                {"2025-09-16": 87, RELEASE: 88, "2025-09-18": None, "2025-09-19": 89}, display=False
            )
        },
        events={
            family: [
                study.Event(
                    released_at=datetime.fromisoformat("2025-09-17T12:00:00+05:30"),
                    title="Synthetic release",
                    source_url=ORIGIN,
                )
            ]
        },
    )
    data_point = _select(study.calculate("fixture", snapshot, study.View.INDIA, family)).measures[0]
    assert str(data_point.baseline) == "2025-09-16"
    assert str(data_point.endpoint) == "2025-09-18"
    assert data_point.baseline_value is None and data_point.change is None
    assert data_point.exclusion == "Missing observation on a required date."


def test_earnings_after_close_preserves_next_session_and_filing_units():
    earnings = study.Snapshot(
        series={
            study.Series.NVDA: _series({"2025-11-19": 100, "2025-11-20": 104}),
            study.Series.SOXX: _series({"2025-11-19": 100, "2025-11-20": 101}),
        }
    )
    row = _select(
        study.calculate("fixture", earnings, study.View.AI, study.Family.EARNINGS), "2025-11-19"
    )
    assert row.nvda_minus_soxx_pp == pytest.approx(3)
    assert str(row.measures[0].endpoint) == "2025-11-20"
    credit = study.Snapshot(series=data.fetch_public("filings"))
    rows = study.calculate("fixture", credit, study.View.CREDIT, study.Family.FILINGS).rows
    first, second = ({move.series: move for move in row.measures} for row in rows[:2])
    assert first[study.Series.NON_ACCRUAL].endpoint_value == 0.9
    assert second[study.Series.NON_ACCRUAL].change == 0.3
    pnl = second[study.Series.REALIZED_PNL]
    assert pnl.change == 95 and pnl.unit == "USD m"


def test_csv_import_and_atomic_snapshot_preserve_gaps_and_old_revisions(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_CROSS_ASSET_DB", str(tmp_path / "research.sqlite3"))
    source = tmp_path / "qqq.csv"
    source.write_text("date,value\n2025-11-19,100\n2025-11-21,102\n", encoding="utf-8")
    first = data.series_csv(study.Series.QQQ, source, "Issuer", ORIGIN, False)
    assert first.values[date(2025, 11, 20)] is None
    old = data.update(series={study.Series.QQQ: first})
    assert data.update(series={study.Series.QQQ: first}) == old
    source.write_text(
        "date,value\n2025-11-19,100\n2025-11-20,101\n2025-11-21,102\n", encoding="utf-8"
    )
    new = data.update(
        series={
            study.Series.QQQ: data.series_csv(study.Series.QQQ, source, "Issuer", ORIGIN, False)
        }
    )
    assert new != old and data.load()[0] == new
    assert data.load(old)[1].series[study.Series.QQQ].values[date(2025, 11, 20)] is None
    source.write_text("date,value\n2025-11-19,100\n2025-11-19,99\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        data.series_csv(study.Series.QQQ, source, "Issuer", ORIGIN, False)
    assert data.load()[0] == new


def test_api_cli_export_and_daily_brief_use_same_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_CROSS_ASSET_DB", str(tmp_path / "research.sqlite3"))
    monkeypatch.setenv("SENTINEL_DASHBOARD_DB", str(tmp_path / "brief.sqlite3"))
    snapshot = data.update(series={study.Series.US2Y: _series({"2025-09-16": 3.5, RELEASE: 3.57})})
    url = "/api/v1/quant/cross-asset"
    headers = {"X-API-Key": "test-token"}
    with TestClient(create_app(api_key="test-token", session_factory=sessionmaker())) as client:
        assert client.get(url).status_code == 401
        assert client.get(url, headers=headers, params={"observations": "2"}).status_code == 422
        report = client.get(
            url, headers=headers, params={"snapshot_id": snapshot, "year": 2025}
        ).json()
        assert report["coverage"]["us2y"] == 1 and len(report["rows"]) == 8
        assert client.get("/dashboard/research", auth=("test", "test-token")).status_code == 200
        assert (
            client.get(url, headers=headers, params={"snapshot_id": "invalid"}).status_code == 404
        )
        response = client.get(
            url + ".csv", headers=headers, params={"snapshot_id": snapshot, "year": 2025}
        )
        assert len(list(csv.DictReader(StringIO(response.text)))) == 24
    result = CliRunner().invoke(
        app, ["quant", "cross-study", "--year", "2025", "--snapshot-id", snapshot]
    )
    assert result.exit_code == 0 and json.loads(result.stdout) == report
    reactions = _market_reactions(date.fromisoformat(RELEASE))
    assert reactions[0][0] == snapshot and reactions[0][2].measures[0].change == 7
    assert _market_reactions(date(2025, 9, 18)) == []
