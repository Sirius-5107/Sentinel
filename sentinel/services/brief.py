"""Generate a local market brief from a bounded RSS coverage window."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
import re
from urllib.parse import quote

import feedparser
import httpx
from loguru import logger

from sentinel.collector.rss import RSSCollector
from sentinel.intelligence.daily_brief import DailyBriefAssembler
from sentinel.intelligence.synthesiser import EventSynthesiser
from sentinel.processing.processor import ArticleProcessor
from sentinel_core.enums import ArticleStatus
from sentinel_core.interfaces.protocols import LLMProviderProtocol
from sentinel_core.models import Article, PipelineRun, Source, Task


def _markdown(text: str) -> str:
    return re.sub(r"([\\`*_{}\[\]<>!|~])", r"\\\1", " ".join(text.split()))


async def collect_day(
    sources: Sequence[Source],
    coverage_date: date,
    client: httpx.AsyncClient,
) -> tuple[list[Article], list[str]]:
    """Collect distinct article URLs for one UTC day and record unavailable feeds."""
    run = PipelineRun(trigger="manual")
    articles: dict[str, Article] = {}
    failed: list[str] = []
    for source in sources:
        try:
            response = await client.get(str(source.url))
            response.raise_for_status()
            feed = feedparser.parse(response.content)
            if not feed.version:
                raise ValueError("Response was not a recognized feed.")
            collector = RSSCollector(parser=lambda _, parsed=feed: parsed)
            collected = await collector.collect(source, run)
            async for article in collected:
                if (article.published_at or article.fetched_at).date() == coverage_date:
                    articles.setdefault(str(article.url), article)
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Feed {} could not be fully read ({})", source.name, type(exc).__name__)
            failed.append(source.name)

    if not sources or len(failed) == len(sources):
        raise ValueError("No configured RSS feed completed collection.")
    return list(articles.values()), failed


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


async def build_brief(
    sources: Sequence[Source],
    coverage_date: date,
    client: httpx.AsyncClient,
    *,
    provider: LLMProviderProtocol | None = None,
) -> str:
    """Collect, process and render one UTC day's RSS coverage with evidence links."""
    articles, failed = await collect_day(sources, coverage_date, client)
    processed = await process_day(articles)
    synthesiser = EventSynthesiser(provider)
    events = await synthesiser.synthesise(processed, require_provider_output=provider is not None)
    brief = DailyBriefAssembler.assemble(
        events, coverage_date=coverage_date, event_provenance=synthesiser.provenance
    )
    evidence = {article.id: article for article in processed}
    by_event = {event.id: event for event in events}
    lines = [f"# Sentinel Daily Brief — {coverage_date} UTC", "", "Draft for review.", ""]
    if failed:
        lines.extend([f"Coverage incomplete. Feed errors: {_markdown(', '.join(failed))}.", ""])
    if not events:
        lines.extend(["No eligible events found in the available feeds for this date.", ""])
    for section in brief.sections:
        lines.extend([f"## {_markdown(section.title)}", ""])
        for event_id in brief.section_event_ids[section.id]:
            event = by_event[event_id]
            lines.extend([f"### {_markdown(event.title)}", "", _markdown(event.summary), ""])
            for article_id in brief.event_article_ids[event_id]:
                article = evidence[article_id]
                url = quote(str(article.url), safe=":/?&=%#@!$'*+,;[]")
                lines.append(f"- [{_markdown(article.title)}]({url})")
            lines.append("")
    return "\n".join(lines)
