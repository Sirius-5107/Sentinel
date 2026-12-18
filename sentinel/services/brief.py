"""Generate a local market brief from a bounded RSS coverage window."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
import os
from pathlib import Path
import sqlite3
from uuid import UUID

import feedparser
import httpx
from loguru import logger
from selectolax.parser import HTMLParser

from sentinel.collector.rss import RSSCollector
from sentinel.collector.scraper import StaticHTMLCollector
from sentinel.config.loaders import load_sources
from sentinel.intelligence.ollama_provider import OLLAMA_BRIEF_GROUP_LIMIT, OllamaProvider
from sentinel.intelligence.openai_provider import OpenAIProvider
from sentinel.intelligence.synthesiser import EventSynthesiser
from sentinel.processing.processor import ArticleProcessor
from sentinel.research import cross_asset as cross
from sentinel.research import cross_asset_data as cross_data
from sentinel.services.brief_rendering import render_brief
from sentinel_core.enums import ArticleStatus, SourceType
from sentinel_core.exceptions.base import IntelligenceError
from sentinel_core.interfaces.protocols import LLMProviderProtocol
from sentinel_core.models import Article, PipelineRun, Source, Task

_ARTICLE_HOSTS = {
    "economictimes.indiatimes.com": {"economictimes.indiatimes.com"},
    "feeds.content.dowjones.io": {"www.marketwatch.com"},
}
_MAX_HTML_BYTES = 1_000_000


async def build_configured_brief(
    coverage_date: date,
    *,
    sources: Path = Path("configs/sources.yaml"),
    provider: str = "openai",
    model: str | None = None,
    allow_model_fallback: bool = False,
    progress: Callable[[str], None] | None = None,
) -> str:
    """Build a brief using the configured feed file and selected model backend."""
    feeds = [source for source in load_sources(sources) if source.source_type == SourceType.RSS]
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    async with (
        httpx.AsyncClient(timeout=20, follow_redirects=True) as client,
        httpx.AsyncClient(timeout=60) as model_client,
    ):
        backend: LLMProviderProtocol | None = None
        if model and provider == "ollama":
            backend = OllamaProvider(model_client, model=model)
        elif model and provider == "openai" and api_key:
            backend = OpenAIProvider(model_client, api_key=api_key, model=model)
        return await build_brief(
            feeds,
            coverage_date,
            client,
            provider=backend,
            allow_model_fallback=allow_model_fallback,
            progress=progress,
            model_group_limit=OLLAMA_BRIEF_GROUP_LIMIT if provider == "ollama" else None,
        )


@dataclass(frozen=True)
class FeedCoverage:
    """Window and article counts observed from one configured source."""

    source: Source
    articles: list[Article]
    retained_dates: frozenset[date]
    failed: bool = False


async def collect_day(
    sources: Sequence[Source],
    coverage_date: date,
    client: httpx.AsyncClient,
) -> tuple[list[Article], list[str]]:
    """Collect distinct article URLs for one UTC day and record unavailable feeds."""
    coverage = await _collect_coverage(sources, coverage_date, client)
    return _unique_articles(coverage), [item.source.name for item in coverage if item.failed]


def _unique_articles(coverage: Sequence[FeedCoverage]) -> list[Article]:
    articles: dict[str, Article] = {}
    for item in coverage:
        for article in item.articles:
            articles.setdefault(str(article.url), article)
    return list(articles.values())


async def _collect_coverage(
    sources: Sequence[Source], coverage_date: date, client: httpx.AsyncClient
) -> list[FeedCoverage]:
    run = PipelineRun(trigger="manual")
    slots = asyncio.Semaphore(8)

    async def collect(source: Source) -> FeedCoverage:
        try:
            async with slots, asyncio.timeout(12):
                response = await client.get(str(source.url))
                response.raise_for_status()
                feed = feedparser.parse(response.content)
            if not feed.version:
                raise ValueError("Response was not a recognized feed.")
            collector = RSSCollector(parser=lambda _, parsed=feed: parsed)
            collected = await collector.collect(source, run)
            articles: list[Article] = []
            retained_dates: set[date] = set()
            async for article in collected:
                if article.published_at:
                    retained_dates.add(article.published_at.date())
                if (article.published_at or article.fetched_at).date() == coverage_date:
                    articles.append(article)
            return FeedCoverage(source, articles, frozenset(retained_dates))
        except (httpx.HTTPError, ValueError, TimeoutError) as exc:
            logger.warning("Feed {} could not be fully read ({})", source.name, type(exc).__name__)
            return FeedCoverage(source, [], frozenset(), failed=True)

    coverage = await asyncio.gather(*(collect(source) for source in sources))
    if all(item.failed for item in coverage):
        raise ValueError("No configured RSS feed completed collection.")
    return coverage


def _plain_text(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(HTMLParser(value).text(separator=" ", strip=True).split())


async def _enrich_articles(
    coverage: Sequence[FeedCoverage], client: httpx.AsyncClient
) -> tuple[list[Article], dict[UUID, str]]:
    articles = _unique_articles(coverage)
    source_hosts = {item.source.id: item.source.url.host for item in coverage}
    # Reserve a few article fetches per publisher so busy feeds leave room for others.
    fetch_ids = {article.id for item in coverage for article in item.articles[:4]}
    scraper = StaticHTMLCollector()
    slots = asyncio.Semaphore(8)

    async def enrich(article: Article) -> tuple[Article, str]:
        excerpt = _plain_text(article.content or article.summary)
        summary = _plain_text(article.summary)
        if excerpt.casefold().strip(".") == article.title.casefold().strip("."):
            excerpt = ""
        if summary.casefold().strip(".") == article.title.casefold().strip("."):
            summary = ""
        level = "RSS excerpt" if excerpt or summary else "headline"
        source_host = source_hosts[article.source_id]
        allowed = _ARTICLE_HOSTS.get(source_host or "", set()) | {source_host}
        if (
            article.id in fetch_ids
            and article.url.scheme == "https"
            and article.url.host in allowed
            and article.url.port == 443
            and article.url.username is None
            and article.url.password is None
        ):
            try:
                async with (
                    slots,
                    asyncio.timeout(8),
                    client.stream("GET", str(article.url), follow_redirects=False) as response,
                ):
                    if response.is_success and "html" in response.headers.get("content-type", ""):
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(data) + len(chunk) > _MAX_HTML_BYTES:
                                break
                            data.extend(chunk)
                        else:
                            body = scraper.extract_article_text(
                                data.decode(response.encoding or "utf-8", errors="replace")
                            )
                            if body and len(body) >= max(200, len(excerpt)):
                                excerpt, level = body[:100_000], "article text"
            except (httpx.HTTPError, TimeoutError, ValueError, LookupError):
                pass
        return article.model_copy(
            update={"content": excerpt or None, "summary": summary or None}
        ), level

    enriched = await asyncio.gather(*(enrich(article) for article in articles))
    return [article for article, _ in enriched], {article.id: level for article, level in enriched}


async def process_day(articles: Sequence[Article]) -> list[Article]:
    """Classify and score coverage while retaining corroborating sources."""
    task = Task(pipeline_run_id=PipelineRun(trigger="manual").id, name="process.coverage")
    processed: list[Article] = []
    # Keep separate publishers as corroborating evidence for event synthesis.
    processor = ArticleProcessor()
    for article in articles:
        result = await processor.process(article, task)
        if result.status == ArticleStatus.PROCESSED:
            processed.append(result)
    return processed


def _market_reactions(coverage_date: date) -> list[tuple[str, cross.Family, cross.Reaction]]:
    try:
        snapshot_id, snapshot = cross_data.load()
    except (OSError, sqlite3.Error, ValueError) as exc:
        logger.warning("Cross-asset evidence could not be loaded ({})", type(exc).__name__)
        return []
    if cross.Series.US2Y not in snapshot.series:
        return []
    return [
        (snapshot_id, family, row)
        for family in (cross.Family.FOMC, cross.Family.CPI)
        for row in cross.calculate(
            snapshot_id, snapshot, cross.View.RATES, family, year=coverage_date.year
        ).rows
        if row.event.released_at.date() == coverage_date
        and any(move.change is not None and move.endpoint == coverage_date for move in row.measures)
    ]


async def build_brief(
    sources: Sequence[Source],
    coverage_date: date,
    client: httpx.AsyncClient,
    *,
    provider: LLMProviderProtocol | None = None,
    allow_model_fallback: bool = False,
    model_timeout: float = 120,
    model_group_limit: int | None = None,
    progress: Callable[[str], None] | None = None,
) -> str:
    """Collect, process and render one UTC day's RSS coverage with evidence links."""
    if progress:
        progress("collecting")
    coverage = await _collect_coverage(sources, coverage_date, client)
    articles, levels = await _enrich_articles(coverage, client)
    if progress:
        progress("processing")
    processed = await process_day(articles)
    synthesiser = EventSynthesiser(provider)
    model_failed = False
    try:
        if progress and provider is not None:
            progress("analyzing")
        async with asyncio.timeout(model_timeout):
            events = await synthesiser.synthesise(
                processed,
                require_provider_output=provider is not None,
                evidence_levels=levels,
                model_group_limit=model_group_limit if model_group_limit is not None else 24,
            )
    except (IntelligenceError, TimeoutError) as exc:
        if not allow_model_fallback:
            if isinstance(exc, TimeoutError):
                raise IntelligenceError(
                    "Daily brief model analysis exceeded its time budget."
                ) from exc
            raise
        model_failed = True
        synthesiser = EventSynthesiser()
        events = await synthesiser.synthesise(processed, evidence_levels=levels)
    if progress:
        progress("preparing")
    return render_brief(
        coverage_date,
        events,
        {article.id: article for article in processed},
        levels,
        synthesiser.provenance,
        synthesiser.analysis,
        failed_feeds=[item.source.name for item in coverage if item.failed],
        outside_retention=[
            item.source.name
            for item in coverage
            if item.retained_dates and coverage_date < min(item.retained_dates)
        ],
        working_feeds=sum(not item.failed for item in coverage),
        model_failed=model_failed,
        market_reactions=_market_reactions(coverage_date),
    )
