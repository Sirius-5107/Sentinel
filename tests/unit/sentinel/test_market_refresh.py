from datetime import UTC, date, datetime

from fastapi.testclient import TestClient
import httpx
from sqlalchemy.orm import sessionmaker

from sentinel.api.app import create_app
from sentinel.research import cross_asset as study
from sentinel.research import cross_asset_data as storage
from sentinel.research import refresh
from sentinel.services.brief import _market_reactions
from sentinel.services.brief_rendering import render_brief

STAMP = datetime(2026, 12, 18, 8, tzinfo=UTC)


def test_fed_calendar_keeps_scheduled_dates_and_uses_statement_time():
    calendar = """
    <div class="panel"><div class="panel-heading"><h4>2026 FOMC Meetings</h4></div>
      <div class="fomc-meeting">
        <div class="fomc-meeting__month">December</div>
        <div class="fomc-meeting__date">8-9*</div>
        <a href="/newsevents/pressreleases/monetary20261209a.htm">HTML</a>
      </div>
    </div>
    <div class="panel"><div class="panel-heading"><h4>2027 FOMC Meetings</h4></div>
      <div class="fomc-meeting"><div class="fomc-meeting__month">Apr/May</div>
        <div class="fomc-meeting__date">30-1</div></div>
    </div>"""

    def respond(request):
        body = (
            calendar if str(request.url) == refresh.FED else "<p>For release at 2:00 p.m. EST</p>"
        )
        return httpx.Response(200, text=body)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        releases, planned = refresh._fed(client, STAMP)
    assert releases[0].released_at == datetime(2026, 12, 9, 19, tzinfo=UTC)
    assert planned[0].day == date(2027, 5, 1)
    assert planned[0].scheduled_at is None


def test_cpi_uses_embargo_and_current_edition_archive_key():
    body = """<pre>Transmission of material in this release is embargoed until
    8:30 a.m. (ET) Thursday, December 10, 2026
    CONSUMER PRICE INDEX - NOVEMBER 2026
    Over the last 12 months, the all items index increased 3.7 percent.</pre>"""
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body))
    ) as client:
        release = refresh._cpi_release(client, refresh.BLS_CURRENT)
    assert release.released_at == datetime(2026, 12, 10, 13, 30, tzinfo=UTC)
    assert release.source_url.endswith("/cpi_12102026.htm")
    assert release.detail.endswith("+3.7%")


def test_refresh_independent_sources_retry_and_preserve_old_snapshots(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_CROSS_ASSET_DB", str(tmp_path / "markets.sqlite"))
    requests = []

    def treasury(_client, now):
        requests.append(now)
        if len(requests) == 1:
            raise httpx.ConnectError("temporary")
        return storage.treasury_series({date(2026, 12, 9): (4.0, 4.3)}, now)

    def blocked(_client, _now):
        request = httpx.Request("GET", refresh.BLS_SCHEDULE)
        response = httpx.Response(403, request=request)
        response.raise_for_status()

    monkeypatch.setattr(refresh, "_treasury", treasury)
    monkeypatch.setattr(refresh, "_fed", lambda _client, _now: ([], []))
    monkeypatch.setattr(refresh, "_cpi", blocked)
    monkeypatch.setattr(refresh, "_cpi_schedule", blocked)
    monkeypatch.setattr(refresh, "sleep", lambda _: None)
    result = refresh.refresh(STAMP)
    first, data = storage.load()
    assert len(requests) == 2 and result["treasury"].succeeded_at == STAMP
    assert len(data.events[study.Family.CPI]) == 12
    assert result["cpi-releases"].error == "Source HTTP 403"
    assert result["cpi-releases"].succeeded_at is None
    refresh.refresh(STAMP)
    assert storage.load()[0] == first
    restated = study.ScheduledRelease(
        day=date(2027, 1, 14), title="December CPI", source_url=refresh.BLS_SCHEDULE
    )
    later = storage.update(scheduled={study.Family.CPI: [restated]}, merge=True)
    assert later != first
    assert storage.load(first)[1].scheduled[study.Family.CPI][0].day == date(2027, 1, 13)


def test_current_year_api_and_brief_when_release_is_waiting(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_CROSS_ASSET_DB", str(tmp_path / "markets.sqlite"))
    monkeypatch.setenv("SENTINEL_DASHBOARD_DB", str(tmp_path / "brief.sqlite"))
    refresh._seed_cpi("cpi-releases", STAMP)
    day = date(2026, 12, 10)
    context = _market_reactions(day)
    brief = render_brief(
        day,
        [],
        {},
        {},
        {},
        {},
        failed_feeds=[],
        outside_retention=[],
        working_feeds=1,
        model_failed=False,
        market_reactions=context,
        generated_at=datetime(2026, 12, 10, 16, tzinfo=UTC),
    )
    assert "Coverage through generation time" in brief
    assert "Same-day Treasury observations are unavailable." in brief
    with TestClient(create_app(api_key="test-key", session_factory=sessionmaker())) as client:
        headers = {"X-API-Key": "test-key"}
        status_path = "/api/v1/quant/cross-asset/status"
        assert client.get(status_path).status_code == 401
        assert 2026 in client.get(status_path, headers=headers).json()["years"]
        report = client.get("/api/v1/quant/cross-asset?year=2026&family=cpi", headers=headers)
        assert report.status_code == 200 and len(report.json()["rows"]) == 12
