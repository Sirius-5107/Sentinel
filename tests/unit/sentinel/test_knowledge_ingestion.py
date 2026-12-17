"""Tests for deterministic typed knowledge resolution and ingestion."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import hashlib
import uuid

from pydantic import HttpUrl
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from sentinel.db.models import (
    Base,
    CompanyORM,
    MarketEventORM,
    OrganizationORM,
    PersonORM,
    ThemeORM,
)
from sentinel.db.repository import (
    ArticleRepository,
    CompanyRepository,
    KnowledgeRepository,
    MarketEventRepository,
    OrganizationRepository,
    PersonRepository,
    SourceRepository,
    ThemeRepository,
)
from sentinel.knowledge.ingestion import KnowledgeIngestionService
from sentinel.knowledge.resolver import EntityResolver
from sentinel.processing.extractor import ExtractedEntity
from sentinel_core.enums import (
    ArticleStatus,
    AssetClass,
    EntityType,
    EventSeverity,
    MarketRegion,
    Sector,
    Sentiment,
    SourceStatus,
    SourceType,
)
from sentinel_core.models import Article, Company, MarketEvent, Organization, Person, Source, Theme


@pytest.fixture()
def session_local():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
        future=True,
    )
    yield session_factory
    engine.dispose()


def _resolver(session_factory) -> EntityResolver:
    return EntityResolver(
        companies=CompanyRepository(lambda: session_factory()),
        people=PersonRepository(lambda: session_factory()),
        organizations=OrganizationRepository(lambda: session_factory()),
        themes=ThemeRepository(lambda: session_factory()),
    )


@pytest.mark.unit
def test_resolver_normalizes_identity_within_each_type(session_local) -> None:
    resolver = _resolver(session_local)

    company = resolver.resolve(ExtractedEntity("  Apple   Inc. ", EntityType.COMPANY))
    same_company = resolver.resolve(ExtractedEntity("APPLE INC.", EntityType.COMPANY))
    person = resolver.resolve(ExtractedEntity("apple inc.", EntityType.PERSON))
    same_person = resolver.resolve(ExtractedEntity(" Apple   Inc. ", EntityType.PERSON))
    organization = resolver.resolve(ExtractedEntity(" Federal   Reserve ", EntityType.ORGANIZATION))

    assert isinstance(company.entity, Company)
    assert isinstance(same_company.entity, Company)
    assert isinstance(person.entity, Person)
    assert isinstance(same_person.entity, Person)
    assert isinstance(organization.entity, Organization)
    assert company.created is True
    assert same_company.created is False
    assert same_company.entity.id == company.entity.id
    assert person.created is True
    assert same_person.created is False
    assert same_person.entity.id == person.entity.id
    assert company.entity.id != person.entity.id
    assert company.entity.name == "Apple Inc."
    assert company.entity.country is None
    assert company.entity.ticker is None
    assert person.entity.full_name == "apple inc."
    assert person.entity.organization_name is None
    assert organization.entity.name == "Federal Reserve"
    assert organization.entity.abbreviation is None


@pytest.mark.unit
def test_resolver_rejects_empty_and_unsupported_mentions(session_local) -> None:
    resolver = _resolver(session_local)

    for unsupported in (EntityType.MARKET, EntityType.UNKNOWN):
        with pytest.raises(ValueError, match="not resolvable"):
            resolver.resolve(ExtractedEntity("New York Stock Exchange", unsupported))

    with pytest.raises(ValueError, match="non-whitespace"):
        resolver.resolve(ExtractedEntity(" \t ", EntityType.COMPANY))
    with pytest.raises(ValueError, match="Unsupported entity type"):
        resolver.resolve(ExtractedEntity("Apple", "company"))  # type: ignore[arg-type]

    with session_local() as session:
        assert session.query(CompanyORM).count() == 0


@pytest.mark.unit
def test_theme_mentions_resolve_only_to_existing_themes(session_local) -> None:
    theme_repository = ThemeRepository(lambda: session_local())
    resolver = _resolver(session_local)
    theme = theme_repository.save_theme(Theme(name="AI Capex Cycle", slug="ai-capex-cycle"))

    found = resolver.resolve(ExtractedEntity(" ai   capex cycle ", EntityType.THEME))
    unresolved = resolver.resolve(ExtractedEntity("Unseeded Theme", EntityType.THEME))

    assert found.entity is not None
    assert found.entity.id == theme.id
    assert found.created is False
    assert unresolved.entity is None
    assert unresolved.created is False

    with session_local() as session:
        assert session.query(ThemeORM).count() == 1


@pytest.mark.unit
def test_normalized_duplicate_legacy_rows_are_not_silently_merged(session_local) -> None:
    repository = CompanyRepository(lambda: session_local())
    repository.save_company(Company(name="Apple"))
    repository.save_company(Company(name="APPLE"))

    with pytest.raises(ValueError, match="Multiple CompanyORM records"):
        repository.get_by_normalized_name("apple")


def _persisted_event(session_factory) -> tuple[MarketEvent, Article]:
    source = SourceRepository(lambda: session_factory()).save_source(
        Source(
            name=f"Knowledge source {uuid.uuid4()}",
            url=HttpUrl(f"https://example.com/source-{uuid.uuid4()}"),
            source_type=SourceType.RSS,
            status=SourceStatus.ACTIVE,
            region=MarketRegion.US,
            asset_class=AssetClass.MACRO,
            language="en",
            weight=1.0,
            fetch_interval_minutes=60,
        )
    )
    article = ArticleRepository(lambda: session_factory()).save_article(
        Article(
            source_id=source.id,
            title="Federal Reserve policy update",
            url=HttpUrl(f"https://example.com/article-{uuid.uuid4()}"),
            content="The Federal Reserve reviewed its policy outlook.",
            summary="A policy outlook update.",
            published_at=None,
            fetched_at=datetime.now(tz=UTC),
            language="en",
            status=ArticleStatus.PROCESSED,
            asset_class=AssetClass.MACRO,
            region=MarketRegion.US,
            sector=Sector.FINANCIALS,
            content_hash=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
        )
    )
    event = MarketEventRepository(lambda: session_factory()).save_market_event(
        MarketEvent(
            title="Policy outlook remains restrictive",
            summary=(
                "The central bank signaled that rates may remain elevated for longer, "
                "affecting borrowing costs, bond yields, and the broader economic outlook."
            ),
            asset_class=AssetClass.MACRO,
            region=MarketRegion.US,
            sector=Sector.FINANCIALS,
            severity=EventSeverity.HIGH,
            sentiment=Sentiment.NEUTRAL,
            sentiment_confidence=0.8,
            importance_score=7.5,
            importance_confidence=0.8,
            occurred_at=datetime.now(tz=UTC),
        ),
        source_article_ids=[article.id],
    )
    return event, article


@pytest.mark.unit
def test_ingestion_is_idempotent_and_preserves_article_provenance(session_local) -> None:
    event, article = _persisted_event(session_local)
    theme_repository = ThemeRepository(lambda: session_local())
    theme = theme_repository.save_theme(Theme(name="AI Capex Cycle", slug="ai-capex-cycle"))
    service = KnowledgeIngestionService(
        resolver=_resolver(session_local),
        knowledge_repository=KnowledgeRepository(lambda: session_local()),
    )
    mentions = [
        ExtractedEntity(" Apple ", EntityType.COMPANY),
        ExtractedEntity("APPLE", EntityType.COMPANY),
        ExtractedEntity("Tim Cook", EntityType.PERSON),
        ExtractedEntity("Federal Reserve", EntityType.ORGANIZATION),
        ExtractedEntity("ai capex cycle", EntityType.THEME),
    ]

    first = service.ingest_market_event(market_event_id=event.id, mentions=mentions)
    second = service.ingest_market_event(market_event_id=event.id, mentions=mentions)

    assert first[0].created is True
    assert first[1].created is False
    assert second[0].created is False
    assert isinstance(first[0].entity, Company)
    assert isinstance(second[0].entity, Company)
    assert second[0].entity is not None
    assert second[0].entity.id == first[0].entity.id
    assert first[-1].entity is not None
    assert first[-1].entity.id == theme.id

    with session_local() as session:
        event_row = session.get(MarketEventORM, str(event.id))
        assert event_row is not None
        assert {row.id for row in event_row.articles} == {str(article.id)}
        assert len(event_row.companies) == 1
        assert len(event_row.people) == 1
        assert len(event_row.organizations) == 1
        assert len(event_row.themes) == 1
        assert session.query(CompanyORM).filter_by(name="Apple").count() == 1
        assert session.query(PersonORM).filter_by(name="Tim Cook").count() == 1
        assert session.query(OrganizationORM).filter_by(name="Federal Reserve").count() == 1
        assert session.query(ThemeORM).filter_by(name="AI Capex Cycle").count() == 1


@pytest.mark.unit
def test_missing_market_event_fails_before_creating_entities(session_local) -> None:
    service = KnowledgeIngestionService(
        resolver=_resolver(session_local),
        knowledge_repository=KnowledgeRepository(lambda: session_local()),
    )

    with pytest.raises(ValueError, match=r"MarketEvent .* does not exist"):
        service.ingest_market_event(
            market_event_id=uuid.uuid4(),
            mentions=[ExtractedEntity("NVIDIA", EntityType.COMPANY)],
        )

    with session_local() as session:
        assert session.query(CompanyORM).count() == 0
        assert session.query(PersonORM).count() == 0
        assert session.query(OrganizationORM).count() == 0


@pytest.mark.unit
def test_invalid_mention_fails_before_any_entity_creation(session_local) -> None:
    event, _ = _persisted_event(session_local)
    service = KnowledgeIngestionService(
        resolver=_resolver(session_local),
        knowledge_repository=KnowledgeRepository(lambda: session_local()),
    )

    with pytest.raises(ValueError, match="not resolvable"):
        service.ingest_market_event(
            market_event_id=event.id,
            mentions=[
                ExtractedEntity("NVIDIA", EntityType.COMPANY),
                ExtractedEntity("New York Stock Exchange", EntityType.MARKET),
            ],
        )

    with session_local() as session:
        assert session.query(CompanyORM).count() == 0


@pytest.mark.unit
def test_ingestion_rolls_back_entities_when_later_resolution_fails(
    session_local, monkeypatch
) -> None:
    event, _ = _persisted_event(session_local)
    resolver = _resolver(session_local)
    original = resolver._resolve_in_session

    def fail_second(mention, name, session):
        if mention.entity_type == EntityType.PERSON:
            raise ValueError("resolution failed")
        return original(mention, name, session)

    monkeypatch.setattr(resolver, "_resolve_in_session", fail_second)
    service = KnowledgeIngestionService(
        resolver=resolver,
        knowledge_repository=KnowledgeRepository(lambda: session_local()),
    )

    with pytest.raises(ValueError, match="resolution failed"):
        service.ingest_market_event(
            market_event_id=event.id,
            mentions=[
                ExtractedEntity("NVIDIA", EntityType.COMPANY),
                ExtractedEntity("Alex Smith", EntityType.PERSON),
            ],
        )

    with session_local() as session:
        assert session.query(CompanyORM).count() == 0
        event_row = session.get(MarketEventORM, str(event.id))
        assert event_row is not None
        assert event_row.companies == []


@pytest.mark.unit
def test_company_identifiers_and_conflicts(session_local) -> None:
    resolver = _resolver(session_local)
    apple = resolver.resolve(ExtractedEntity("Apple", EntityType.COMPANY, ticker="NASDAQ:AAPL"))
    assert apple.created and apple.entity is not None
    same = resolver.resolve(ExtractedEntity("Apple Inc", EntityType.COMPANY, ticker="NASDAQ:AAPL"))
    assert same.entity is not None and same.entity.id == apple.entity.id
    unknown = resolver.resolve(ExtractedEntity("Apple", EntityType.COMPANY, ticker="NYSE:APLE"))
    assert unknown.entity is None
    other = resolver.resolve(ExtractedEntity("Other", EntityType.COMPANY, isin="US0378331005"))
    assert other.created
    conflict = resolver.resolve(
        ExtractedEntity("Apple", EntityType.COMPANY, ticker="NASDAQ:AAPL", isin="US0378331005")
    )
    assert conflict.entity is None


@pytest.mark.unit
def test_person_context_disambiguates_and_missing_context_does_not_guess(session_local) -> None:
    resolver = _resolver(session_local)
    first = resolver.resolve(
        ExtractedEntity("Alex Smith", EntityType.PERSON, organization_name="Acme")
    )
    second = resolver.resolve(
        ExtractedEntity("Alex Smith", EntityType.PERSON, organization_name="Beta")
    )
    assert first.entity is not None and second.entity is not None
    assert first.entity.id != second.entity.id
    match = resolver.resolve(
        ExtractedEntity("alex smith", EntityType.PERSON, organization_name="ACME")
    )
    assert match.entity is not None and match.entity.id == first.entity.id
    ambiguous = resolver.resolve(ExtractedEntity("Alex Smith", EntityType.PERSON))
    assert ambiguous.entity is None and not ambiguous.created


@pytest.mark.unit
def test_concurrent_ingestion_reuses_entity_and_link(tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'concurrent.db'}", future=True)
    Base.metadata.create_all(bind=engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    event, _ = _persisted_event(sessions)

    def ingest(name):
        service = KnowledgeIngestionService(
            resolver=_resolver(sessions),
            knowledge_repository=KnowledgeRepository(lambda: sessions()),
        )
        return service.ingest_market_event(
            market_event_id=event.id, mentions=[ExtractedEntity(name, EntityType.COMPANY)]
        )[0]

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(ingest, ["Nvidia", "NVIDIA"])
    assert first.entity is not None and second.entity is not None
    assert first.entity.id == second.entity.id
    assert first.created != second.created
    with sessions() as session:
        row = session.get(MarketEventORM, str(event.id))
        assert row is not None and len(row.companies) == 1
        assert session.query(CompanyORM).count() == 1
    engine.dispose()


@pytest.mark.unit
def test_ingestion_rejects_event_without_evidence(session_local) -> None:
    event, _ = _persisted_event(session_local)
    with session_local.begin() as session:
        row = session.get(MarketEventORM, str(event.id))
        assert row is not None
        row.articles = []
    service = KnowledgeIngestionService(
        resolver=_resolver(session_local),
        knowledge_repository=KnowledgeRepository(lambda: session_local()),
    )

    with pytest.raises(ValueError, match="no supporting Articles"):
        service.ingest_market_event(
            market_event_id=event.id,
            mentions=[ExtractedEntity("NVIDIA", EntityType.COMPANY)],
        )
    with session_local() as session:
        assert session.query(CompanyORM).count() == 0
