"""Read-only HTTP access to Sentinel's stored intelligence."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
import hmac
import os
from pathlib import Path
import sqlite3
from time import perf_counter
from typing import Annotated, cast
from uuid import UUID

from dotenv import load_dotenv
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.security import APIKeyHeader, HTTPBasic, HTTPBasicCredentials
import plotly
from pydantic import BaseModel, StringConstraints
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.base import RequestResponseEndpoint

from sentinel.api import reads
from sentinel.api.dashboard_jobs import BriefJob, BriefJobs, with_publication
from sentinel.knowledge.search import KnowledgeSearch
from sentinel.operations import record
from sentinel.research import cross_asset as cross
from sentinel.research import cross_asset_data as cross_data
from sentinel.research import refresh as market_refresh
from sentinel.research.fomc import prices
from sentinel.research.fomc.study import Dataset, Horizon, Study, Ticker, as_csv, calculate

_DASHBOARD = Path(__file__).with_name("dashboard")
_header = APIKeyHeader(name="X-API-Key", auto_error=False)
_basic = HTTPBasic(auto_error=False)
KeyHeader = Annotated[str | None, Depends(_header)]
DocsCredentials = Annotated[HTTPBasicCredentials | None, Depends(_basic)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=2_147_483_647)]
StudyYear = Annotated[int | None, Query(ge=2021, le=2025)]
CrossAssetYear = Annotated[int | None, Query(ge=2021, le=9999)]
SnapshotId = Annotated[str | None, Query(min_length=1, max_length=80)]
SearchTerm = Annotated[
    str,
    Query(),
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2000, pattern=r"^[^\x00]+$"),
]


class Page[T](BaseModel):
    """A bounded page of records in a stable sort order."""

    items: list[T]
    limit: int
    offset: int


class BriefRequest(BaseModel):
    """Coverage window chosen in the dashboard."""

    day: date


class DashboardBriefState(BaseModel):
    """Initial dashboard state for a fresh or returning reader."""

    today: date
    draft: BriefJob | None
    active: BriefJob | None


def _authorize(request: Request, key: str | None, *, challenge: str = "APIKey") -> None:
    expected = cast("str", request.app.state.api_key)
    if not expected:
        raise HTTPException(503, "Sentinel API credentials are not configured.")
    if key is None or not hmac.compare_digest(key.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            401,
            "A valid Sentinel API key is required.",
            headers={
                "WWW-Authenticate": challenge,
            },
        )


def _require_key(request: Request, response: Response, key: KeyHeader) -> None:
    _authorize(request, key)
    response.headers["Cache-Control"] = "no-store"


def _browser_key(
    request: Request, response: Response, key: KeyHeader, credentials: DocsCredentials
) -> None:
    if key is None and credentials is not None:
        key = credentials.password
    _authorize(
        request,
        key,
        challenge='Basic realm="Sentinel"',
    )
    response.headers["Cache-Control"] = "no-store"


def _sessions(request: Request) -> Callable[[], Session]:
    return cast("Callable[[], Session]", request.app.state.session_factory)


def _session(factory: Annotated[Callable[[], Session], Depends(_sessions)]) -> Iterator[Session]:
    with factory() as session:
        yield session


def _found[T](item: T | None, resource: str) -> T:
    if item is None:
        raise HTTPException(404, f"{resource} not found.")
    return item


Database = Annotated[Session, Depends(_session)]
_router = APIRouter(prefix="/api/v1", dependencies=[Depends(_require_key)])


@_router.get("/quant/cross-asset", tags=["Quantitative Research"])
def cross_asset_study(
    view: cross.View = cross.View.RATES,
    family: cross.Family = cross.Family.FOMC,
    year: CrossAssetYear = None,
    observations: int = 1,
    snapshot_id: SnapshotId = None,
) -> cross.Report:
    """Compare observed changes on native calendars around a sourced release."""
    if observations not in {1, 5}:
        raise HTTPException(422, "Choose 1 or 5 observations.")
    try:
        key, snapshot = cross_data.load(snapshot_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise HTTPException(503, "Cross-asset storage is unavailable.") from exc
    return cross.calculate(key, snapshot, view, family, observations, year)


@_router.get("/quant/cross-asset.csv", tags=["Quantitative Research"], response_class=Response)
def cross_asset_csv(
    view: cross.View = cross.View.RATES,
    family: cross.Family = cross.Family.FOMC,
    year: CrossAssetYear = None,
    observations: int = 1,
    snapshot_id: SnapshotId = None,
) -> Response:
    """Download the displayed cross-asset research with its source dates and exclusions."""
    report = cross_asset_study(view, family, year, observations, snapshot_id)
    return Response(
        cross.export(report),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{family}-{view}.csv"',
            "Cache-Control": "no-store",
        },
    )


@_router.get("/quant/cross-asset/status", tags=["Quantitative Research"])
def cross_asset_status() -> market_refresh.Overview:
    """Expose upcoming releases and the latest refresh outcome per data source."""
    try:
        return market_refresh.overview()
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise HTTPException(503, "Cross-asset storage is unavailable.") from exc


@_router.get("/quant/fomc", tags=["Quantitative Research"])
def fomc_study(
    ticker: Ticker = Ticker.SPY,
    horizon: Horizon = Horizon.FULL_1,
    year: StudyYear = None,
    dataset: Dataset = Dataset.HISTORICAL,
    snapshot_id: SnapshotId = None,
) -> Study:
    """Retrieve FOMC event returns with timestamps, inputs, and exclusions."""
    try:
        snapshot = prices.load(prices.snapshot_path(), dataset, snapshot_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "Quantitative research storage is unavailable.") from exc
    return calculate(ticker, horizon, year, dataset, snapshot)


@_router.get("/quant/fomc.csv", tags=["Quantitative Research"], response_class=Response)
def fomc_csv(
    ticker: Ticker = Ticker.SPY,
    horizon: Horizon = Horizon.FULL_1,
    year: StudyYear = None,
    dataset: Dataset = Dataset.HISTORICAL,
    snapshot_id: SnapshotId = None,
) -> Response:
    """Download the filtered FOMC study, including excluded observations."""
    report = fomc_study(ticker, horizon, year, dataset, snapshot_id)
    return Response(
        as_csv(report),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="fomc-{dataset}-{ticker}-{horizon}.csv"',
            "Cache-Control": "no-store",
        },
    )


@_router.get("/articles", tags=["Articles"])
def articles(db: Database, limit: Limit = 20, offset: Offset = 0) -> Page[reads.ArticleSummary]:
    """List article metadata newest first."""
    return Page(
        items=reads.list_articles(db, limit=limit, offset=offset), limit=limit, offset=offset
    )


@_router.get("/articles/{article_id}", tags=["Articles"])
def article(article_id: UUID, db: Database) -> reads.ArticleDetail:
    """Retrieve an article with its stored content."""
    return _found(reads.get_article(db, article_id), "Article")


@_router.get("/events", tags=["Events"])
def events(db: Database, limit: Limit = 20, offset: Offset = 0) -> Page[reads.EventRead]:
    """List market events with source references, newest first."""
    return Page(items=reads.list_events(db, limit=limit, offset=offset), limit=limit, offset=offset)


@_router.get("/events/{event_id}", tags=["Events"])
def event(event_id: UUID, db: Database) -> reads.EventRead:
    """Retrieve an event and the articles that support it."""
    return _found(reads.get_event(db, event_id), "Market event")


@_router.get("/briefs", tags=["Briefs"])
def briefs(db: Database, limit: Limit = 20, offset: Offset = 0) -> Page[reads.BriefSummary]:
    """List persisted briefs by coverage date."""
    return Page(items=reads.list_briefs(db, limit=limit, offset=offset), limit=limit, offset=offset)


@_router.get("/briefs/{brief_id}", tags=["Briefs"])
def brief(brief_id: UUID, db: Database) -> reads.BriefRead:
    """Retrieve a persisted brief with ordered sections and linked events."""
    return _found(reads.get_brief(db, brief_id), "Brief")


@_router.get("/entities/{kind}", tags=["Entities"])
def entities(
    kind: reads.EntityKind, db: Database, limit: Limit = 20, offset: Offset = 0
) -> Page[reads.Entity]:
    """List entities of the requested type."""
    return Page(
        items=reads.list_entities(db, kind, limit=limit, offset=offset), limit=limit, offset=offset
    )


@_router.get("/entities/{kind}/{entity_id}", tags=["Entities"])
def entity(kind: reads.EntityKind, entity_id: UUID, db: Database) -> reads.Entity:
    """Retrieve one company, person, organization, or theme by its ID."""
    return _found(reads.get_entity(db, kind, entity_id), "Entity")


@_router.get("/search", tags=["Search"])
def search(
    q: SearchTerm, factory: Annotated[Callable[[], Session], Depends(_sessions)], limit: Limit = 20
) -> list[reads.EventRead]:
    """Rank matching market events with PostgreSQL full-text search."""
    with factory() as session:
        if session.get_bind().dialect.name != "postgresql":
            raise HTTPException(503, "Full-text search requires PostgreSQL.")
    return [
        reads.EventRead(
            event=hit.event,
            articles=[
                reads.ArticleRef.model_validate(source, from_attributes=True)
                for source in hit.articles
            ],
        )
        for hit in KnowledgeSearch(factory).search_events(q, limit=limit)
    ]


def create_app(
    *, api_key: str | None = None, session_factory: Callable[[], Session] | None = None
) -> FastAPI:
    """Build an app with optional credentials and sessions supplied by the caller."""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        load_dotenv()
        application.state.brief_jobs = BriefJobs(
            Path(os.getenv("SENTINEL_DASHBOARD_DB") or ".sentinel/dashboard.sqlite3")
        )
        application.state.api_key = (
            api_key if api_key is not None else os.getenv("SENTINEL_API_KEY", "").strip()
        )
        if session_factory is not None:
            application.state.session_factory = session_factory
            yield
            return
        from sentinel.db.session import get_database_url

        engine = create_engine(get_database_url())
        application.state.session_factory = sessionmaker(
            engine, autoflush=False, expire_on_commit=False
        )
        try:
            yield
        finally:
            engine.dispose()

    application = FastAPI(
        title="Sentinel API",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    application.include_router(_router)

    @application.middleware("http")
    async def request_metrics(request: Request, call_next: RequestResponseEndpoint) -> Response:
        started = perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = getattr(request.scope.get("route"), "path", None)
            record(
                "http_request",
                route=route,
                status=status,
                duration_ms=round((perf_counter() - started) * 1000, 2),
            )

    @application.get("/livez", include_in_schema=False)
    def liveness() -> Response:
        return Response(status_code=204)

    @application.get("/readyz", include_in_schema=False)
    def readiness(request: Request, db: Database) -> Response:
        if not request.app.state.api_key:
            return Response(status_code=503)
        try:
            db.execute(text("SELECT id FROM market_events LIMIT 1"))
        except SQLAlchemyError:
            return Response(status_code=503)
        return Response(status_code=204)

    @application.exception_handler(OperationalError)
    async def database_unavailable(_request: Request, _exc: OperationalError) -> JSONResponse:
        return JSONResponse({"detail": "Sentinel storage is unavailable."}, status_code=503)

    @application.get("/docs", include_in_schema=False, dependencies=[Depends(_browser_key)])
    def docs(request: Request) -> HTMLResponse:
        response = get_swagger_ui_html(
            openapi_url=f"{request.scope.get('root_path', '')}/openapi.json",
            title="Sentinel API documentation",
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @application.get("/openapi.json", include_in_schema=False, dependencies=[Depends(_browser_key)])
    def openapi() -> JSONResponse:
        return JSONResponse(application.openapi(), headers={"Cache-Control": "no-store"})

    @application.get("/dashboard", include_in_schema=False, dependencies=[Depends(_browser_key)])
    def dashboard() -> FileResponse:
        return FileResponse(_DASHBOARD / "brief.html", headers={"Cache-Control": "no-store"})

    @application.get(
        "/dashboard/markets", include_in_schema=False, dependencies=[Depends(_browser_key)]
    )
    def dashboard_markets() -> FileResponse:
        return FileResponse(_DASHBOARD / "index.html", headers={"Cache-Control": "no-store"})

    @application.get(
        "/dashboard/quant", include_in_schema=False, dependencies=[Depends(_browser_key)]
    )
    def dashboard_quant() -> FileResponse:
        return FileResponse(_DASHBOARD / "quant.html", headers={"Cache-Control": "no-store"})

    application.add_api_route(
        "/dashboard/quant/study",
        fomc_study,
        include_in_schema=False,
        dependencies=[Depends(_browser_key)],
    )
    application.add_api_route(
        "/dashboard/quant/study.csv",
        fomc_csv,
        include_in_schema=False,
        dependencies=[Depends(_browser_key)],
    )

    @application.get("/dashboard/quant.js", include_in_schema=False)
    def dashboard_quant_script() -> FileResponse:
        return FileResponse(_DASHBOARD / "quant.js")

    @application.get("/dashboard/quant.css", include_in_schema=False)
    def dashboard_quant_styles() -> FileResponse:
        return FileResponse(_DASHBOARD / "quant.css")

    @application.get(
        "/dashboard/research", include_in_schema=False, dependencies=[Depends(_browser_key)]
    )
    def dashboard_research() -> FileResponse:
        return FileResponse(_DASHBOARD / "research.html", headers={"Cache-Control": "no-store"})

    @application.get("/dashboard/research.js", include_in_schema=False)
    def dashboard_research_script() -> FileResponse:
        return FileResponse(_DASHBOARD / "research.js")

    application.add_api_route(
        "/dashboard/research/status",
        cross_asset_status,
        include_in_schema=False,
        dependencies=[Depends(_browser_key)],
    )

    application.add_api_route(
        "/dashboard/research/study",
        cross_asset_study,
        include_in_schema=False,
        dependencies=[Depends(_browser_key)],
    )
    application.add_api_route(
        "/dashboard/research/study.csv",
        cross_asset_csv,
        include_in_schema=False,
        dependencies=[Depends(_browser_key)],
    )

    @application.get("/dashboard/brief.js", include_in_schema=False)
    def dashboard_brief_script() -> FileResponse:
        return FileResponse(_DASHBOARD / "brief.js")

    @application.get(
        "/dashboard/briefs", include_in_schema=False, dependencies=[Depends(_browser_key)]
    )
    def dashboard_briefs(request: Request, response: Response) -> DashboardBriefState:
        jobs = cast("BriefJobs", request.app.state.brief_jobs)
        draft, active = jobs.latest()
        response.headers["Cache-Control"] = "no-store"
        return DashboardBriefState(
            today=datetime.now(UTC).date(), draft=with_publication(draft), active=active
        )

    @application.get(
        "/dashboard/briefs/{job_id}", include_in_schema=False, dependencies=[Depends(_browser_key)]
    )
    def dashboard_brief_job(job_id: UUID, request: Request, response: Response) -> BriefJob:
        jobs = cast("BriefJobs", request.app.state.brief_jobs)
        response.headers["Cache-Control"] = "no-store"
        return _found(with_publication(jobs.read(job_id.hex)), "Brief job")

    @application.post(
        "/dashboard/briefs",
        status_code=202,
        include_in_schema=False,
        dependencies=[Depends(_browser_key)],
    )
    async def dashboard_generate(
        body: BriefRequest, request: Request, tasks: BackgroundTasks, response: Response
    ) -> BriefJob:
        if request.headers.get("X-Sentinel-Action") != "generate":
            raise HTTPException(403, "Open the dashboard to generate a brief.")
        if body.day > datetime.now(UTC).date():
            raise HTTPException(422, "Choose a coverage date on or before today in UTC.")
        jobs = cast("BriefJobs", request.app.state.brief_jobs)
        job, created = jobs.request(body.day)
        if created:
            tasks.add_task(jobs.run, job)
        response.headers["Cache-Control"] = "no-store"
        return job

    @application.get(
        "/dashboard/events", include_in_schema=False, dependencies=[Depends(_browser_key)]
    )
    def dashboard_events(db: Database, response: Response) -> list[reads.EventRead]:
        response.headers["Cache-Control"] = "no-store"
        return reads.list_events(db, limit=100, offset=0)

    @application.get("/dashboard/plotly.js", include_in_schema=False)
    def dashboard_plotly() -> FileResponse:
        return FileResponse(Path(plotly.__file__).parent / "package_data" / "plotly.min.js")

    @application.get("/dashboard/dashboard.js", include_in_schema=False)
    def dashboard_script() -> FileResponse:
        return FileResponse(_DASHBOARD / "dashboard.js")

    @application.get("/dashboard/dashboard.css", include_in_schema=False)
    def dashboard_styles() -> FileResponse:
        return FileResponse(_DASHBOARD / "dashboard.css")

    return application


app = create_app()
