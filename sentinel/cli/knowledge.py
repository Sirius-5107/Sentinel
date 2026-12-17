"""Local commands for accumulating and querying market event evidence."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
import json
import os
from pathlib import Path
from typing import Annotated, Any

from dotenv import load_dotenv
import httpx
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
import typer

from sentinel.config.loaders import load_sources
from sentinel.knowledge.openai_embeddings import OpenAIEmbeddings
from sentinel.knowledge.search import EventHit, KnowledgeSearch
from sentinel.services.knowledge_collection import ingest_knowledge_day
from sentinel_core.enums import SourceType
from sentinel_core.exceptions.base import SentinelError

app = typer.Typer(help="Ingest and search market event knowledge.")
Limit = Annotated[int, typer.Option(min=1, max=100)]


@contextmanager
def _database(
    *, command: str = "Knowledge", require_postgres: bool = True
) -> Iterator[sessionmaker[Session]]:
    load_dotenv()
    from sentinel.db.session import get_database_url

    engine = create_engine(get_database_url())
    try:
        if require_postgres and engine.dialect.name != "postgresql":
            raise ValueError("Set SENTINEL_DB_URL to your migrated PostgreSQL database.")
        yield sessionmaker(engine, autoflush=False, expire_on_commit=False)
    except (ValueError, SentinelError) as exc:
        typer.echo(f"{command} command failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    except SQLAlchemyError as exc:
        typer.echo(
            "Database operation failed. Check connectivity and Alembic migrations.", err=True
        )
        raise typer.Exit(1) from exc
    finally:
        engine.dispose()


def _event_json(hit: EventHit) -> dict[str, Any]:
    return {
        "event": hit.event.model_dump(mode="json"),
        "articles": [
            {"id": str(article.id), "title": article.title, "url": str(article.url)}
            for article in hit.articles
        ],
    }


def _embedding_provider(client: httpx.AsyncClient, model: str) -> OpenAIEmbeddings:
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        raise ValueError("Set OPENAI_API_KEY for embedding requests.")
    return OpenAIEmbeddings(client, api_key=key, model=model)


@app.command("ingest")
def ingest(
    day: Annotated[str | None, typer.Option("--date", help="UTC date (YYYY-MM-DD).")] = None,
    sources: Annotated[Path, typer.Option(exists=True, dir_okay=False)] = Path(
        "configs/sources.yaml"
    ),
) -> None:
    """Accumulate one UTC day of RSS evidence and its typed entities."""
    try:
        coverage = date.fromisoformat(day) if day else datetime.now(UTC).date()
    except ValueError as exc:
        raise typer.BadParameter("Expected YYYY-MM-DD.", param_hint="--date") from exc

    async def run(sessions: sessionmaker[Session]) -> tuple[int, list[str]]:
        feeds = [item for item in load_sources(sources) if item.source_type == SourceType.RSS]
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            return await ingest_knowledge_day(feeds, coverage, client, sessions)

    with _database() as sessions:
        events, failed = asyncio.run(run(sessions))
    typer.echo(json.dumps({"events_processed": events, "failed_feeds": failed}))


@app.command("search")
def search(
    query: str,
    entities: Annotated[
        bool, typer.Option(help="Find typed entities and their recent events.")
    ] = False,
    limit: Limit = 20,
) -> None:
    """Search persisted events or typed entities by text."""
    with _database() as sessions:
        knowledge = KnowledgeSearch(sessions)
        if entities:
            results = [
                {
                    "type": type(hit.entity).__name__,
                    "entity": hit.entity.model_dump(mode="json"),
                    "events": [_event_json(event) for event in hit.events],
                }
                for hit in knowledge.search_entities(query, limit=limit)
            ]
        else:
            results = [_event_json(hit) for hit in knowledge.search_events(query, limit=limit)]
    typer.echo(json.dumps(results, indent=2))


@app.command("index")
def index(model: str = "text-embedding-3-large", limit: Limit = 20) -> None:
    """Index up to LIMIT events with missing or stale embeddings."""

    async def run(knowledge: KnowledgeSearch) -> int:
        async with httpx.AsyncClient(timeout=60) as client:
            provider = _embedding_provider(client, model)
            return await knowledge.index_events(provider, model=f"openai:{model}", limit=limit)

    with _database() as sessions:
        count = asyncio.run(run(KnowledgeSearch(sessions)))
    typer.echo(json.dumps({"indexed": count}))


@app.command("semantic")
def semantic(query: str, model: str = "text-embedding-3-large", limit: Limit = 20) -> None:
    """Search indexed events by meaning with supporting article links."""

    async def run(knowledge: KnowledgeSearch) -> list[EventHit]:
        async with httpx.AsyncClient(timeout=60) as client:
            provider = _embedding_provider(client, model)
            return await knowledge.search_semantic(
                query, provider, model=f"openai:{model}", limit=limit
            )

    with _database() as sessions:
        hits = asyncio.run(run(KnowledgeSearch(sessions)))
    typer.echo(json.dumps([_event_json(hit) for hit in hits], indent=2))
