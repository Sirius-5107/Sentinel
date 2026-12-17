"""PostgreSQL integration tests for the Phase 2 persistence baseline."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import os
import uuid

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import feedparser
from pydantic import HttpUrl
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from sentinel.api.app import create_app
from sentinel.collector.rss import RSSCollector
from sentinel.db.models import ArticleORM, SourceORM
from sentinel.db.repository import (
    ArticleRepository,
    DuplicateArticleError,
    KnowledgeRepository,
    MarketEventRepository,
    SourceRepository,
    ThemeRepository,
)
from sentinel.knowledge.ingestion import KnowledgeIngestionService
from sentinel.knowledge.search import EMBEDDING_DIMENSIONS, KnowledgeSearch
from sentinel.processing.extractor import ExtractedEntity
from sentinel.services.ingestion import IngestionService
from sentinel_core.enums import AssetClass, EntityType, MarketRegion, SourceStatus, SourceType
from sentinel_core.models.article import Article
from sentinel_core.models.source import Source
from sentinel_core.models.theme import Theme
from tests.unit.sentinel.test_knowledge_ingestion import _persisted_event, _resolver

pytestmark = pytest.mark.integration


def _require_postgres_url() -> str:
    database_url = os.getenv("SENTINEL_DB_URL")
    if not database_url:
        pytest.skip(
            "Skipping PostgreSQL integration tests: set SENTINEL_DB_URL to "
            "postgresql+psycopg://... before running the integration suite."
        )
    if not database_url.startswith("postgresql+psycopg://"):
        pytest.fail(
            "PostgreSQL integration tests require SENTINEL_DB_URL to use the "
            "canonical format: postgresql+psycopg://..."
        )
    return database_url


def _build_source(name: str = "Postgres Feed") -> Source:
    return Source(
        name=name,
        url=HttpUrl("https://example.com/rss.xml"),
        source_type=SourceType.RSS,
        status=SourceStatus.ACTIVE,
        region=MarketRegion.GLOBAL,
        asset_class=AssetClass.MACRO,
        language="en",
        weight=1.0,
        fetch_interval_minutes=60,
    )


def _upgrade(engine: Engine, revision: str = "head") -> None:
    with engine.begin() as connection:
        config = Config("alembic.ini", attributes={"connection": connection})
        command.upgrade(config, revision)


@pytest.fixture
def empty_postgres_engine() -> Iterator[Engine]:
    database_url = make_url(_require_postgres_url())
    target_db = f"sentinel_test_{uuid.uuid4().hex}"
    admin = create_engine(database_url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {target_db}"))
    engine = create_engine(database_url.set(database=target_db))
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE {target_db}"))
        admin.dispose()


@pytest.fixture
def postgres_engine(empty_postgres_engine: Engine) -> Engine:
    _upgrade(empty_postgres_engine)
    return empty_postgres_engine


def test_postgres_alembic_upgrade_from_clean_database(empty_postgres_engine: Engine) -> None:
    _upgrade(empty_postgres_engine, "20260820_initial_schema")
    _upgrade(empty_postgres_engine)
    with Session(empty_postgres_engine) as session:
        tables = session.connection().dialect.get_table_names(session.connection())
    assert {"sources", "articles", "market_event_embeddings"}.issubset(set(tables))


def test_postgres_api_search_returns_event_and_citations(empty_postgres_engine: Engine) -> None:
    engine = empty_postgres_engine
    previous_revision = "20261207_knowledge_search"
    _upgrade(engine, previous_revision)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    event, article = _persisted_event(sessions)
    _upgrade(engine)
    api_key = "postgres-search-fixture-key"
    with TestClient(
        create_app(api_key=api_key, session_factory=sessions), headers={"X-API-Key": api_key}
    ) as client:
        response = client.get("/api/v1/search", params={"q": "restrictive"})
        assert response.status_code == 200
        result = response.json()
        assert len(result) == 1
        assert result[0]["event"]["id"] == str(event.id)
        assert result[0]["articles"] == [
            {"id": str(article.id), "title": article.title, "url": str(article.url)}
        ]
        MarketEventRepository(sessions).save_market_event(
            event.model_copy(
                update={
                    "title": "Monetary policy shifts towards easing",
                    "summary": (
                        "The central bank indicated that borrowing costs could fall as inflation "
                        "slows, supporting consumer demand and lowering corporate financing costs."
                    ),
                }
            ),
            source_article_ids=[article.id],
        )
        assert client.get("/api/v1/search", params={"q": "restrictive"}).json() == []
        matches = client.get("/api/v1/search", params={"q": "easing"}).json()
        assert [match["event"]["id"] for match in matches] == [str(event.id)]
        assert matches[0]["articles"] == result[0]["articles"]

    with engine.begin() as connection:
        config = Config("alembic.ini", attributes={"connection": connection})
        command.downgrade(config, previous_revision)
        index = connection.execute(
            text("""
            SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_market_events_knowledge_fts'
        """)
        ).scalar_one()
        assert "USING gin (to_tsvector" in index
    _upgrade(engine)
    assert [hit.event.id for hit in KnowledgeSearch(sessions).search_events("easing")] == [event.id]


def test_postgres_source_and_article_persistence(postgres_engine: Engine) -> None:
    session_local = sessionmaker(
        bind=postgres_engine, autoflush=False, expire_on_commit=False, future=True
    )
    source_repo = SourceRepository(lambda: session_local())
    article_repo = ArticleRepository(lambda: session_local())

    source = _build_source("Postgres Source")
    saved_source = source_repo.save_source(source)
    assert saved_source.name == source.name

    article = Article(
        source_id=saved_source.id,
        title="Postgres article",
        url=HttpUrl("https://example.com/postgres-article"),
        content="Body text",
        content_hash="d" * 64,
        fetched_at=datetime.now(tz=UTC),
    )
    saved_article = article_repo.save_article(article)
    assert saved_article.id is not None
    assert article_repo.get_by_url(str(saved_article.url)) is not None

    with Session(postgres_engine) as session:
        source_row = session.get(SourceORM, str(saved_source.id))
        article_row = session.get(ArticleORM, str(saved_article.id))
        assert source_row is not None
        assert article_row is not None
        assert article_row.source_id == str(saved_source.id)


def test_postgres_duplicate_url_and_hash_are_rejected(postgres_engine: Engine) -> None:
    session_local = sessionmaker(
        bind=postgres_engine, autoflush=False, expire_on_commit=False, future=True
    )
    source_repo = SourceRepository(lambda: session_local())
    article_repo = ArticleRepository(lambda: session_local())

    source = _build_source("Postgres Duplicate Source")
    saved_source = source_repo.save_source(source)

    first = Article(
        source_id=saved_source.id,
        title="Original",
        url=HttpUrl("https://example.com/duplicate"),
        content="Body text",
        content_hash="e" * 64,
        fetched_at=datetime.now(tz=UTC),
    )
    article_repo.save_article(first)

    duplicate_url = Article(
        source_id=saved_source.id,
        title="Different title",
        url=HttpUrl("https://example.com/duplicate"),
        content="Body text 2",
        content_hash="f" * 64,
        fetched_at=datetime.now(tz=UTC),
    )
    with pytest.raises(DuplicateArticleError):
        article_repo.save_article(duplicate_url)

    same_hash = Article(
        source_id=saved_source.id,
        title="Same hash",
        url=HttpUrl("https://example.com/another"),
        content="Body text 3",
        content_hash="e" * 64,
        fetched_at=datetime.now(tz=UTC),
    )
    with pytest.raises(DuplicateArticleError):
        article_repo.save_article(same_hash)


@pytest.mark.asyncio
async def test_postgres_rss_ingestion_to_postgres(postgres_engine: Engine) -> None:
    session_local = sessionmaker(
        bind=postgres_engine, autoflush=False, expire_on_commit=False, future=True
    )
    source_repo = SourceRepository(lambda: session_local())
    article_repo = ArticleRepository(lambda: session_local())
    collector = RSSCollector(
        parser=lambda _: feedparser.parse(
            """<?xml version=\"1.0\" encoding=\"UTF-8\"?>
            <rss version=\"2.0\"><channel><title>Example</title><link>https://example.com</link>
            <item><title>Fed holds rates steady</title><link>https://example.com/articles/fed-rates</link>
            <guid>fed-rates</guid><pubDate>Mon, 19 Aug 2026 10:00:00 +0000</pubDate>
            <description>Rates remain steady.</description></item>
            </channel></rss>"""
        )
    )
    service = IngestionService(source_repo, article_repo, collector)

    source = _build_source("RSS Postgres Source")
    saved = await service.ingest_source(source)
    assert len(saved) == 1

    with Session(postgres_engine) as session:
        count = session.execute(text("SELECT COUNT(*) FROM articles")).scalar_one()
        assert count == 1


def test_postgres_knowledge_ingestion_retries(postgres_engine: Engine) -> None:
    sessions = sessionmaker(bind=postgres_engine, autoflush=False, expire_on_commit=False)
    event, article = _persisted_event(sessions)
    service = KnowledgeIngestionService(
        resolver=_resolver(sessions),
        knowledge_repository=KnowledgeRepository(lambda: sessions()),
    )
    mention = ExtractedEntity("NVIDIA", EntityType.COMPANY)
    first = service.persist_event(
        event, source_article_ids=[article.id], mentions=[mention], ingestion_key="fixture"
    )
    second = service.persist_event(
        event.model_copy(update={"id": uuid.uuid4()}),
        source_article_ids=[article.id],
        mentions=[mention],
        ingestion_key="fixture",
    )
    assert first[0].created is True
    assert second[0].created is False
    assert first[0].entity == second[0].entity
    with Session(postgres_engine) as session:
        assert session.execute(text("SELECT COUNT(*) FROM market_events")).scalar_one() == 1
        assert session.execute(text("SELECT COUNT(*) FROM market_event_company")).scalar_one() == 1
        assert (
            session.execute(
                text("SELECT COUNT(*) FROM article_market_event WHERE article_id = :article_id"),
                {"article_id": str(article.id)},
            ).scalar_one()
            == 1
        )


def test_postgres_concurrent_knowledge_ingestion(postgres_engine: Engine) -> None:
    sessions = sessionmaker(bind=postgres_engine, autoflush=False, expire_on_commit=False)
    event, _ = _persisted_event(sessions)

    def ingest(name: str) -> object:
        service = KnowledgeIngestionService(
            resolver=_resolver(sessions),
            knowledge_repository=KnowledgeRepository(lambda: sessions()),
        )
        return service.ingest_market_event(
            market_event_id=event.id,
            mentions=[ExtractedEntity(name, EntityType.COMPANY)],
        )[0].entity

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(ingest, ["Nvidia", "NVIDIA"])
    assert first == second
    with Session(postgres_engine) as session:
        assert session.execute(text("SELECT COUNT(*) FROM companies")).scalar_one() == 1
        assert session.execute(text("SELECT COUNT(*) FROM market_event_company")).scalar_one() == 1


@pytest.mark.asyncio
async def test_postgres_knowledge_search_and_index_replay(postgres_engine: Engine) -> None:
    sessions = sessionmaker(postgres_engine, autoflush=False, expire_on_commit=False)
    first, first_source = _persisted_event(sessions)
    second, second_source = _persisted_event(sessions)
    unrelated, unrelated_source = _persisted_event(sessions)
    repo = MarketEventRepository(sessions)
    title = "Nvidia raises semiconductor guidance"
    for event in (first, second):
        repo.save_market_event(
            event.model_copy(update={"title": title}),
            source_article_ids=[first_source.id, second_source.id],
        )
    repo.save_market_event(
        unrelated.model_copy(update={"title": "Central bank releases policy minutes"}),
        source_article_ids=[unrelated_source.id],
    )
    theme = ThemeRepository(sessions).save_theme(Theme(name="Chip Demand", slug="chip-demand"))
    ThemeRepository(sessions).save_theme(Theme(name="Missing Evidence", slug="missing-evidence"))
    service = KnowledgeIngestionService(
        resolver=_resolver(sessions), knowledge_repository=KnowledgeRepository(sessions)
    )
    service.ingest_market_event(
        market_event_id=first.id,
        mentions=[
            ExtractedEntity("Nvidia", EntityType.COMPANY, ticker="NASDAQ:NVDA"),
            ExtractedEntity(
                "Example Analyst", EntityType.PERSON, organization_name="Chip Institute"
            ),
            ExtractedEntity("Chip Institute", EntityType.ORGANIZATION),
            ExtractedEntity("Chip Demand", EntityType.THEME),
        ],
    )

    search = KnowledgeSearch(sessions)
    expected = sorted([first.id, second.id])
    text_hits = search.search_events('"semiconductor guidance"', limit=2)
    assert [hit.event.id for hit in text_hits] == expected
    assert {article.id for article in text_hits[0].articles} == {first_source.id, second_source.id}
    assert [hit.event.id for hit in search.search_events(title, limit=1)] == expected[:1]
    assert search.search_events("offshore wind") == []
    assert search.search_entities("NASDAQ:NVDA")[0].events[0].event.id == first.id
    assert {type(hit.entity).__name__ for hit in search.search_entities("Chip Institute")} == {
        "Person",
        "Organization",
    }
    assert search.search_entities("Chip Demand")[0].entity.id == theme.id
    assert search.search_entities("Missing Evidence") == []
    assert search.entity_events(theme)[0].event.id == first.id

    class Embeddings:
        async def embed(self, text: str) -> list[float]:
            basis = [1.0, 0.0] if text.startswith(("Nvidia", "graphics")) else [0.0, 1.0]
            return basis + [0.0] * (EMBEDDING_DIMENSIONS - len(basis))

    provider = Embeddings()
    assert await search.index_events(provider, model="fixture-a", limit=2) == 2
    assert await search.index_events(provider, model="fixture-a") == 1
    assert await search.index_events(provider, model="fixture-a") == 0
    assert await search.search_semantic("graphics demand", provider, model="fixture-b") == []
    semantic = await search.search_semantic("graphics demand", provider, model="fixture-a", limit=2)
    assert [hit.event.id for hit in semantic] == expected
    assert {article.id for article in semantic[0].articles} == {first_source.id, second_source.id}
    repo.save_market_event(
        first.model_copy(update={"title": "Central bank press conference"}),
        source_article_ids=[first_source.id],
    )
    stale = await search.search_semantic("graphics demand", provider, model="fixture-a")
    assert first.id not in [hit.event.id for hit in stale]
    assert await search.index_events(provider, model="fixture-a") == 1
    refreshed = await search.search_semantic("graphics demand", provider, model="fixture-a")
    assert refreshed[0].event.id == second.id
    assert first.id in [hit.event.id for hit in refreshed]
