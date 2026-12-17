"""Independent application service for attaching extracted knowledge to MarketEvents."""

from __future__ import annotations

from collections.abc import Sequence
import uuid

from sqlalchemy.orm import Session

from sentinel.db.repository import KnowledgeRepository, MarketEventRepository
from sentinel.knowledge.resolver import EntityResolution, EntityResolver
from sentinel.processing.extractor import ExtractedEntity
from sentinel_core.models import Company, MarketEvent, Organization, Person, Theme


class KnowledgeIngestionService:
    """Resolve typed mentions and add their persistent links to an existing event."""

    def __init__(
        self,
        *,
        resolver: EntityResolver,
        knowledge_repository: KnowledgeRepository,
    ) -> None:
        """Bind the resolver and repository for independent event ingestion."""
        self._resolver = resolver
        self._knowledge_repository = knowledge_repository

    def ingest_market_event(
        self,
        *,
        market_event_id: uuid.UUID,
        mentions: Sequence[ExtractedEntity],
    ) -> list[EntityResolution]:
        """Ingest mentions independently of report assembly.

        The event is validated before entity creation, and repository relationship
        writes are additive/idempotent. Existing Article provenance is untouched.
        """
        for mention in mentions:
            self._resolver.validate_mention(mention)

        with self._knowledge_repository.transaction() as session:
            self._knowledge_repository.save_market_event_knowledge(
                market_event_id=market_event_id, session=session
            )
            return self._resolve_and_link(market_event_id, mentions, session)

    def persist_event(
        self,
        event: MarketEvent,
        *,
        source_article_ids: Sequence[uuid.UUID],
        mentions: Sequence[ExtractedEntity],
        ingestion_key: str | None = None,
    ) -> list[EntityResolution]:
        """Persist a validated event, original evidence, and entity links atomically."""
        for mention in mentions:
            self._resolver.validate_mention(mention)
        with self._knowledge_repository.transaction() as session:
            persisted = MarketEventRepository.save_in_session(
                session, event, source_article_ids=source_article_ids, ingestion_key=ingestion_key
            )
            return self._resolve_and_link(persisted.id, mentions, session)

    def _resolve_and_link(
        self,
        market_event_id: uuid.UUID,
        mentions: Sequence[ExtractedEntity],
        session: Session,
    ) -> list[EntityResolution]:
        resolutions = [self._resolver.resolve(mention, session=session) for mention in mentions]
        company_ids: list[uuid.UUID] = []
        person_ids: list[uuid.UUID] = []
        organization_ids: list[uuid.UUID] = []
        theme_ids: list[uuid.UUID] = []
        for resolution in resolutions:
            entity = resolution.entity
            if isinstance(entity, Company):
                company_ids.append(entity.id)
            elif isinstance(entity, Person):
                person_ids.append(entity.id)
            elif isinstance(entity, Organization):
                organization_ids.append(entity.id)
            elif isinstance(entity, Theme):
                theme_ids.append(entity.id)

        self._knowledge_repository.save_market_event_knowledge(
            market_event_id=market_event_id,
            company_ids=company_ids,
            person_ids=person_ids,
            organization_ids=organization_ids,
            theme_ids=theme_ids,
            session=session,
        )
        return resolutions


__all__ = ["KnowledgeIngestionService"]
