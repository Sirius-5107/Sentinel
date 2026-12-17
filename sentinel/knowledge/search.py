"""PostgreSQL knowledge retrieval and independently retryable vector indexing."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
import math

from sqlalchemy import Select, func, literal_column, select, text
from sqlalchemy.orm import Session, selectinload

from sentinel.db.models import (
    ArticleORM,
    CompanyORM,
    MarketEventORM,
    OrganizationORM,
    PersonORM,
    ThemeORM,
)
from sentinel.knowledge.resolver import KnowledgeRecord
from sentinel_core.enums import Sector
from sentinel_core.interfaces.protocols import EmbeddingProviderProtocol
from sentinel_core.models import Article, Company, MarketEvent, Organization, Person, Theme

EMBEDDING_DIMENSIONS = 3072
_EVENT_DOCUMENT = literal_column("market_events.search_document")
_ENTITY_DOCUMENTS = (
    (
        CompanyORM,
        literal_column("name || ' ' || coalesce(ticker, '') || ' ' || coalesce(isin, '')"),
    ),
    (PersonORM, literal_column("name || ' ' || coalesce(organization_name, '')")),
    (OrganizationORM, literal_column("name || ' ' || coalesce(abbreviation, '')")),
    (ThemeORM, ThemeORM.name),
)


@dataclass(frozen=True)
class EventHit:
    """An event and the original articles that support it."""

    event: MarketEvent
    articles: tuple[Article, ...]


@dataclass(frozen=True)
class EntityHit:
    """A typed identity and its most recent source-linked events."""

    entity: KnowledgeRecord
    events: tuple[EventHit, ...]


def _event_hit(row: MarketEventORM) -> EventHit:
    return EventHit(
        row.to_domain(),
        tuple(article.to_domain() for article in sorted(row.articles, key=lambda a: a.id)),
    )


def _hits(session: Session, query: Select[tuple[MarketEventORM]]) -> list[EventHit]:
    rows = session.scalars(query.options(selectinload(MarketEventORM.articles)))
    return [_event_hit(row) for row in rows if row.articles]


def _limit(limit: int) -> int:
    if not 1 <= limit <= 100:
        raise ValueError("Limit must be between 1 and 100.")
    return limit


def _query(query: str) -> str:
    if not query.strip() or len(query) > 2000:
        raise ValueError("Search query must contain between 1 and 2000 characters.")
    return query.strip()


def _vector(values: Sequence[float]) -> str:
    if len(values) != EMBEDDING_DIMENSIONS:
        raise ValueError(f"Expected {EMBEDDING_DIMENSIONS} embedding dimensions.")
    if any(not math.isfinite(value) or abs(value) > 1e18 for value in values):
        raise ValueError("Embeddings must contain finite float32-safe values.")
    if max(map(abs, values)) < 1e-18:
        raise ValueError("A cosine embedding must have nonzero length.")
    length = math.hypot(*values)
    return "[" + ",".join(str(value / length) for value in values) + "]"


class KnowledgeSearch:
    """Find validated events and typed identities without exposing database details."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """Bind a migrated PostgreSQL database."""
        self._session_factory = session_factory

    def _session(self) -> Session:
        session = self._session_factory()
        if session.get_bind().dialect.name != "postgresql":
            session.close()
            raise ValueError("Knowledge search requires PostgreSQL with the vector migration.")
        return session

    def search_events(self, query: str, *, limit: int = 20) -> list[EventHit]:
        """Rank event title and summary by full-text relevance."""
        config = literal_column("'english'")
        search = func.websearch_to_tsquery(config, _query(query))
        statement = (
            select(MarketEventORM)
            .where(_EVENT_DOCUMENT.bool_op("@@")(search), MarketEventORM.articles.any())
            .order_by(func.ts_rank_cd(_EVENT_DOCUMENT, search).desc(), MarketEventORM.id)
            .limit(_limit(limit))
        )
        with self._session() as session:
            return _hits(session, statement)

    def search_entities(self, query: str, *, limit: int = 20) -> list[EntityHit]:
        """Search company, person, organization and theme text with event evidence."""
        limit = _limit(limit)
        config = literal_column("'simple'")
        search = func.websearch_to_tsquery(config, _query(query))
        matches: list[tuple[float, str, KnowledgeRecord]] = []
        with self._session() as session:
            for model, document in _ENTITY_DOCUMENTS:
                vector = func.to_tsvector(config, document)
                rank = func.ts_rank_cd(vector, search).label("rank")
                rows = session.execute(
                    select(model, rank)
                    .where(
                        vector.bool_op("@@")(search),
                        model.market_events.any(MarketEventORM.articles.any()),
                    )
                    .order_by(rank.desc(), model.id)
                    .limit(limit)
                )
                matches.extend((score, model.__tablename__, row.to_domain()) for row, score in rows)
            matches.sort(key=lambda item: (-item[0], item[1], item[2].id))
            return [
                EntityHit(entity, tuple(self._entity_events(session, entity, limit=5)))
                for _, _, entity in matches[:limit]
            ]

    def entity_events(self, entity: KnowledgeRecord, *, limit: int = 20) -> list[EventHit]:
        """Return a typed entity's source-linked event history, newest first."""
        with self._session() as session:
            return self._entity_events(session, entity, limit=_limit(limit))

    def research_subject(self, kind: str, identifier: str) -> Company | Theme:
        """Resolve an exact company ID/name/ticker or theme ID/name for research."""
        identifier = _query(identifier).lower()
        with self._session_factory() as session:
            if kind == "company":
                company = session.get(CompanyORM, identifier)
                if company is not None:
                    return company.to_domain()
                companies = session.scalars(
                    select(CompanyORM)
                    .where(
                        (func.lower(CompanyORM.name) == identifier)
                        | (func.lower(CompanyORM.ticker) == identifier)
                    )
                    .limit(2)
                ).all()
                matches = [row.to_domain() for row in companies]
            elif kind == "theme":
                theme = session.get(ThemeORM, identifier)
                if theme is not None:
                    return theme.to_domain()
                themes = session.scalars(
                    select(ThemeORM).where(func.lower(ThemeORM.name) == identifier).limit(2)
                ).all()
                matches = [row.to_domain() for row in themes]
            else:
                raise ValueError("Expected a company or theme.")
        if not matches:
            raise ValueError(f"No {kind} matched {identifier!r}.")
        if len(matches) > 1:
            raise ValueError(f"Multiple {kind} matches. Use the entity ID.")
        return matches[0]

    def research_events(
        self,
        *,
        start: datetime,
        end: datetime,
        subject: Company | Theme | Sector | None = None,
        limit: int = 20,
    ) -> list[EventHit]:
        """Retrieve sourced events in [start, end) without post-window articles."""
        if start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError("Expected an increasing timezone-aware research window.")
        evidence_time = func.coalesce(ArticleORM.published_at, ArticleORM.fetched_at)
        statement = select(MarketEventORM).where(
            MarketEventORM.occurred_at >= start,
            MarketEventORM.occurred_at < end,
            MarketEventORM.articles.any(),
            ~MarketEventORM.articles.any(evidence_time >= end),
        )
        if isinstance(subject, Company):
            statement = statement.where(
                MarketEventORM.companies.any(CompanyORM.id == str(subject.id))
            )
        elif isinstance(subject, Theme):
            statement = statement.where(MarketEventORM.themes.any(ThemeORM.id == str(subject.id)))
        elif subject is not None:
            statement = statement.where(MarketEventORM.sector == subject.value)
        with self._session_factory() as session:
            return _hits(
                session,
                statement.order_by(MarketEventORM.occurred_at.desc(), MarketEventORM.id).limit(
                    _limit(limit)
                ),
            )

    @staticmethod
    def _entity_events(session: Session, entity: KnowledgeRecord, *, limit: int) -> list[EventHit]:
        if isinstance(entity, Company):
            linked = MarketEventORM.companies.any(CompanyORM.id == str(entity.id))
        elif isinstance(entity, Person):
            linked = MarketEventORM.people.any(PersonORM.id == str(entity.id))
        elif isinstance(entity, Organization):
            linked = MarketEventORM.organizations.any(OrganizationORM.id == str(entity.id))
        else:
            linked = MarketEventORM.themes.any(ThemeORM.id == str(entity.id))
        return _hits(
            session,
            select(MarketEventORM)
            .where(linked, MarketEventORM.articles.any())
            .order_by(MarketEventORM.occurred_at.desc(), MarketEventORM.id)
            .limit(limit),
        )

    def _pending(self, model: str, limit: int) -> Sequence[tuple[str, str, str]]:
        with self._session() as session:
            statement = text("""
                SELECT event.id, event.title, event.summary
                FROM market_events AS event
                LEFT JOIN market_event_embeddings AS vector
                  ON vector.market_event_id = event.id AND vector.model = :model
                WHERE (vector.market_event_id IS NULL
                       OR vector.content_hash <> md5(event.title || chr(10) || event.summary))
                  AND EXISTS (SELECT 1 FROM article_market_event WHERE market_event_id = event.id)
                ORDER BY event.id LIMIT :limit
            """)
            return session.execute(statement, {"model": model, "limit": limit}).tuples().all()

    async def index_events(
        self, provider: EmbeddingProviderProtocol, *, model: str, limit: int = 20
    ) -> int:
        """Embed missing or changed events; commit each successful result for safe retries."""
        model = self._model(model)
        indexed = 0
        for event_id, title, summary in self._pending(model, _limit(limit)):
            vector = _vector(await provider.embed(f"{title}\n{summary}"))
            with self._session() as session, session.begin():
                row = session.get(MarketEventORM, event_id, with_for_update=True)
                if row is None or (row.title, row.summary) != (title, summary) or not row.articles:
                    continue
                statement = text("""
                    INSERT INTO market_event_embeddings
                        (market_event_id, model, content_hash, embedding)
                    VALUES (:id, :model, md5(:content), CAST(:vector AS vector))
                    ON CONFLICT (market_event_id, model) DO UPDATE
                    SET content_hash = excluded.content_hash, embedding = excluded.embedding
                    WHERE market_event_embeddings.content_hash <> excluded.content_hash
                    RETURNING market_event_id
                """)
                result = session.execute(
                    statement,
                    {
                        "id": event_id,
                        "model": model,
                        "content": f"{title}\n{summary}",
                        "vector": vector,
                    },
                ).scalar_one_or_none()
                indexed += int(result is not None)
        return indexed

    async def search_semantic(
        self, query: str, provider: EmbeddingProviderProtocol, *, model: str, limit: int = 20
    ) -> list[EventHit]:
        """Rank current event vectors in one model's coordinate space by cosine distance."""
        limit = _limit(limit)
        model = self._model(model)
        query = _query(query)
        with self._session() as session:
            vector = _vector(await provider.embed(query))
            statement = text("""
                SELECT event.* FROM market_event_embeddings AS vector
                JOIN market_events AS event ON event.id = vector.market_event_id
                WHERE vector.model = :model
                  AND vector.content_hash = md5(event.title || chr(10) || event.summary)
                  AND EXISTS (SELECT 1 FROM article_market_event WHERE market_event_id = event.id)
                ORDER BY vector.embedding <=> CAST(:vector AS vector), event.id
                LIMIT :limit
            """)
            statement_with_evidence = (
                select(MarketEventORM)
                .from_statement(statement)
                .options(selectinload(MarketEventORM.articles))
            )
            rows = session.scalars(
                statement_with_evidence, {"vector": vector, "model": model, "limit": limit}
            )
            return [_event_hit(row) for row in rows if row.articles]

    @staticmethod
    def _model(model: str) -> str:
        if not model.strip() or len(model) > 128:
            raise ValueError("Embedding model must contain between 1 and 128 characters.")
        return model.strip()
