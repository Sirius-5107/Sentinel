"""Exercise the API against a real local corpus, without a network server."""

from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from tests.unit.sentinel.test_knowledge_ingestion import _persisted_event

from sentinel.api import dashboard_jobs
from sentinel.api.app import create_app
from sentinel.db.models import Base
from sentinel.db.repository import (
    CompanyRepository,
    DailyBriefRepository,
    OrganizationRepository,
    PersonRepository,
    ThemeRepository,
)
from sentinel.intelligence.daily_brief import DailyBriefAssembler
from sentinel_core.models import Company, Organization, Person, Theme

_KEY = "api-integration-fixture-key"
_HEADERS = {"X-API-Key": _KEY}
_PREFIX = "/api/v1"


@pytest.fixture(autouse=True)
def dashboard_storage(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SENTINEL_DASHBOARD_DB", str(tmp_path / "briefs.sqlite3"))


@pytest.fixture
def sessions() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()


def test_api_credentials_and_schema(sessions: sessionmaker[Session], monkeypatch) -> None:
    with TestClient(create_app(api_key=_KEY, session_factory=sessions)) as client:
        for path in (f"{_PREFIX}/articles", f"{_PREFIX}/search?q=policy", "/docs", "/openapi.json"):
            assert client.get(path).status_code == 401
            assert client.get(path, headers={"X-API-Key": "wrong"}).status_code == 401

        docs = client.get("/docs", auth=("sentinel", _KEY))
        assert docs.status_code == 200
        assert "SwaggerUIBundle" in docs.text
        assert "/openapi.json" in docs.text
        schema = client.get("/openapi.json", headers=_HEADERS)
        assert schema.status_code == 200
        openapi = schema.json()
        assert f"{_PREFIX}/articles" in openapi["paths"]
        assert {"type": "apiKey", "in": "header", "name": "X-API-Key"} in openapi["components"][
            "securitySchemes"
        ].values()
        assert _KEY not in schema.text

    monkeypatch.setenv("SENTINEL_API_KEY", "")
    with TestClient(create_app(api_key="", session_factory=sessions)) as unconfigured:
        assert unconfigured.get(f"{_PREFIX}/articles", headers=_HEADERS).status_code == 503
        assert unconfigured.get("/openapi.json", headers=_HEADERS).status_code == 503


def test_dashboard_authenticates_and_serves_source_links(sessions: sessionmaker[Session]) -> None:
    event, article = _persisted_event(sessions)
    with TestClient(create_app(api_key=_KEY, session_factory=sessions)) as client:
        for route in ("/dashboard", "/dashboard/markets", "/dashboard/events", "/dashboard/briefs"):
            assert client.get(route).status_code == 401
            assert client.get(route, auth=("sentinel", "wrong")).status_code == 401
        auth = ("sentinel", _KEY)
        page = client.get("/dashboard", auth=auth)
        assert page.status_code == 200
        assert "Daily Brief" in page.text
        for asset in ("dashboard.css", "dashboard.js", "plotly.js"):
            assert client.get(f"/dashboard/{asset}").status_code == 200
        data = client.get("/dashboard/events", auth=auth)
        assert data.headers["Cache-Control"] == "no-store"
        assert data.json()[0]["event"]["id"] == str(event.id)
        assert data.json()[0]["articles"] == [
            {"id": str(article.id), "title": article.title, "url": str(article.url)}
        ]


def test_dashboard_generates_drafts_and_keeps_last_success(sessions, monkeypatch) -> None:
    async def generate(day, *, progress, **_):
        progress("collecting")
        if day.day == 10:
            raise ValueError("Fixture feeds unavailable.")
        return "# Brief\n\n## Macro\n\n[Source](https://example.com/news)"

    monkeypatch.setattr(dashboard_jobs, "build_configured_brief", generate)
    headers = _HEADERS | {"X-Sentinel-Action": "generate"}
    with TestClient(create_app(api_key=_KEY, session_factory=sessions)) as client:
        assert (
            client.post(
                "/dashboard/briefs", json={"day": "2026-11-09"}, headers=_HEADERS
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/dashboard/briefs", json={"day": "2999-01-01"}, headers=headers
            ).status_code
            == 422
        )
        first = client.post("/dashboard/briefs", json={"day": "2026-11-09"}, headers=headers)
        assert first.status_code == 202
        assert (
            client.get(f"/dashboard/briefs/{first.json()['id']}", headers=_HEADERS).json()["status"]
            == "ready"
        )
        second = client.post("/dashboard/briefs", json={"day": "2026-11-10"}, headers=headers)
        assert second.status_code == 202
    with TestClient(create_app(api_key=_KEY, session_factory=sessions)) as client:
        state = client.get("/dashboard/briefs", headers=_HEADERS).json()
        assert state["draft"]["id"] == first.json()["id"]
        assert state["active"]["status"] == "failed"


def test_health_probes_distinguish_liveness_from_missing_schema() -> None:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    sessions = sessionmaker(engine)
    try:
        with TestClient(create_app(api_key=_KEY, session_factory=sessions)) as client:
            assert client.get("/livez").status_code == 204
            assert client.get("/readyz").status_code == 503
            Base.metadata.create_all(engine)
            assert client.get("/readyz").status_code == 204
    finally:
        engine.dispose()


def test_api_returns_stored_resources_and_provenance(sessions: sessionmaker[Session]) -> None:
    event, article = _persisted_event(sessions)
    _, another_article = _persisted_event(sessions)
    brief = DailyBriefAssembler.assemble(
        [event],
        coverage_date=datetime.now(tz=UTC).date(),
        event_provenance={event.id: (article.id,)},
    )
    DailyBriefRepository(sessions).save_daily_report(
        brief.report,
        sections=brief.sections,
        section_event_ids=brief.section_event_ids,
        event_article_ids=brief.event_article_ids,
    )
    entities = {
        "company": CompanyRepository(sessions).save_company(Company(name="Example Company")),
        "person": PersonRepository(sessions).save_person(Person(full_name="Example Analyst")),
        "organization": OrganizationRepository(sessions).save_organization(
            Organization(name="Example Association")
        ),
        "theme": ThemeRepository(sessions).save_theme(
            Theme(name="Example Theme", slug="example-theme")
        ),
    }
    with TestClient(create_app(api_key=_KEY, session_factory=sessions), headers=_HEADERS) as client:
        pages = [
            client.get(f"{_PREFIX}/articles", params={"limit": 1, "offset": offset})
            for offset in range(3)
        ]
        assert all(response.status_code == 200 for response in pages)
        first, second, empty = [response.json() for response in pages]
        assert {first["items"][0]["id"], second["items"][0]["id"]} == {
            str(article.id),
            str(another_article.id),
        }
        assert "content" not in first["items"][0]
        assert (first["limit"], second["offset"], empty["items"]) == (1, 1, [])
        assert client.get(f"{_PREFIX}/articles?limit=101").status_code == 422
        assert client.get(f"{_PREFIX}/articles?offset=-1").status_code == 422
        assert client.get(f"{_PREFIX}/articles/{uuid4()}").status_code == 404
        assert client.get(f"{_PREFIX}/articles/not-a-uuid").status_code == 422
        detail = client.get(f"{_PREFIX}/articles/{article.id}")
        assert detail.status_code == 200
        assert detail.headers["Cache-Control"] == "no-store"
        assert detail.json()["content"] == article.content

        event_detail = client.get(f"{_PREFIX}/events/{event.id}")
        assert event_detail.status_code == 200
        assert event_detail.json()["event"]["id"] == str(event.id)
        assert event_detail.json()["articles"] == [
            {"id": str(article.id), "title": article.title, "url": str(article.url)}
        ]
        assert client.get(f"{_PREFIX}/events").status_code == 200

        brief_detail = client.get(f"{_PREFIX}/briefs/{brief.report.id}")
        assert brief_detail.status_code == 200
        assert brief_detail.json()["brief"]["id"] == str(brief.report.id)
        assert {"error_message", "pipeline_run_id"}.isdisjoint(brief_detail.json()["brief"])
        section = brief_detail.json()["sections"][0]
        assert section["section"]["id"] == str(brief.sections[0].id)
        assert section["event_ids"] == [str(event.id)]
        assert client.get(f"{_PREFIX}/briefs").status_code == 200

        for kind, entity in entities.items():
            listed = client.get(f"{_PREFIX}/entities/{kind}")
            assert listed.status_code == 200
            assert listed.json()["items"][0]["id"] == str(entity.id)
            detail = client.get(f"{_PREFIX}/entities/{kind}/{entity.id}")
            assert detail.status_code == 200
            assert detail.json()["id"] == str(entity.id)
        assert client.get(f"{_PREFIX}/search?q=policy").status_code == 503
