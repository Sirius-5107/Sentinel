"""Populate the searchable knowledge store independently of daily reports."""

from collections.abc import Callable, Sequence
from datetime import date
import hashlib
import re
import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from sentinel.db.models import ThemeORM
from sentinel.db.repository import (
    ArticleRepository,
    CompanyRepository,
    DuplicateArticleError,
    KnowledgeRepository,
    SourceRepository,
)
from sentinel.intelligence.synthesiser import EventSynthesiser
from sentinel.knowledge.ingestion import KnowledgeIngestionService
from sentinel.knowledge.resolver import EntityResolver
from sentinel.processing.extractor import EntityExtractor, ExtractedEntity
from sentinel.services.brief import collect_day, process_day
from sentinel_core.enums import EntityType
from sentinel_core.models import Article, Source


async def ingest_knowledge_day(
    sources: Sequence[Source],
    coverage_date: date,
    client: httpx.AsyncClient,
    session_factory: Callable[[], Session],
) -> tuple[int, list[str]]:
    """Replay one day of RSS evidence using stable article IDs and event replay keys."""
    articles, failed = await collect_day(sources, coverage_date, client)
    source_repo = SourceRepository(session_factory)
    article_repo = ArticleRepository(session_factory)
    source_by_id = {source.id: source for source in sources}
    saved_sources: dict[uuid.UUID, Source] = {}
    stored: list[Article] = []
    for article in articles:
        existing = article_repo.get_by_url(str(article.url))
        if existing is not None:
            stored.append(existing)
            continue
        source = source_by_id[article.source_id]
        saved_source = saved_sources.get(source.id)
        if saved_source is None:
            try:
                saved_source = source_repo.save_source(source)
            except DuplicateArticleError:
                saved_source = source_repo.get_by_name(source.name)
                if saved_source is None:
                    raise
            saved_sources[source.id] = saved_source
        try:
            saved = article_repo.save_article(
                article.model_copy(update={"source_id": saved_source.id})
            )
        except DuplicateArticleError:
            duplicate = article_repo.get_by_url(str(article.url))
            if duplicate is None:
                raise
            saved = duplicate
        stored.append(saved)

    processed = await process_day(stored)
    synthesiser = EventSynthesiser()
    events = await synthesiser.synthesise(processed)
    evidence = {article.id: article for article in processed}
    ingestion = KnowledgeIngestionService(
        resolver=EntityResolver(companies=CompanyRepository(session_factory)),
        knowledge_repository=KnowledgeRepository(session_factory),
    )
    extractor = EntityExtractor()
    with session_factory() as session:
        themes = list(session.scalars(select(ThemeORM.name)))
    for event in events:
        article_ids = synthesiser.provenance[event.id]
        mentions_by_name: dict[tuple[EntityType, str], set[ExtractedEntity]] = {}
        for article_id in article_ids:
            article = evidence[article_id]
            mentions = await extractor.extract(article)
            coverage = " ".join(filter(None, (article.title, article.summary, article.content)))
            mentions.extend(
                ExtractedEntity(theme, EntityType.THEME)
                for theme in themes
                if re.search(rf"(?<!\w){re.escape(theme)}(?!\w)", coverage, re.IGNORECASE)
            )
            for mention in mentions:
                mentions_by_name.setdefault((mention.entity_type, mention.name), set()).add(mention)
        resolved_input: list[ExtractedEntity] = []
        for _, variants in sorted(mentions_by_name.items()):
            specific = [
                mention
                for mention in variants
                if mention.ticker or mention.isin or mention.organization_name
            ]
            if len(specific) == 1:
                resolved_input.extend(specific)
            elif not specific:
                resolved_input.extend(variants)
        key_input = ",".join(sorted(str(article_id) for article_id in article_ids))
        key = "rss-v1:" + hashlib.sha256(key_input.encode()).hexdigest()
        ingestion.persist_event(
            event,
            source_article_ids=article_ids,
            ingestion_key=key,
            mentions=resolved_input,
        )
    return len(events), failed
