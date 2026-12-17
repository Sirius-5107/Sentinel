"""Sentinel's local command-line interface."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
import os
from pathlib import Path
from typing import Annotated

from dotenv import load_dotenv
import httpx
import typer

from sentinel.cli.knowledge import app as knowledge_app
from sentinel.cli.publish import app as publish_app
from sentinel.cli.research import app as research_app
from sentinel.config.loaders import load_sources
from sentinel.intelligence.openai_provider import OpenAIProvider
from sentinel.services.brief import build_brief
from sentinel_core.enums import SourceType
from sentinel_core.exceptions.base import SentinelError

app = typer.Typer(no_args_is_help=True)
app.add_typer(knowledge_app, name="knowledge")
app.add_typer(research_app, name="research")
app.add_typer(publish_app, name="publish")


@app.callback()
def main() -> None:
    """Run Sentinel commands."""


@app.command()
def brief(
    day: Annotated[str | None, typer.Option("--date", help="UTC date (YYYY-MM-DD).")] = None,
    sources: Annotated[Path, typer.Option(exists=True, dir_okay=False)] = Path(
        "configs/sources.yaml"
    ),
    model: Annotated[str | None, typer.Option(help="Opt in to an OpenAI chat model.")] = None,
    output: Annotated[Path | None, typer.Option(dir_okay=False)] = None,
) -> None:
    """Build a draft Markdown brief from configured RSS feeds."""
    try:
        coverage_date = date.fromisoformat(day) if day else datetime.now(UTC).date()
    except ValueError as exc:
        raise typer.BadParameter("Expected an ISO date (YYYY-MM-DD).", param_hint="--date") from exc
    load_dotenv()
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if model and not api_key:
        raise typer.BadParameter("Set OPENAI_API_KEY to use an OpenAI model.", param_hint="--model")

    async def run() -> str:
        configured = [
            source for source in load_sources(sources) if source.source_type == SourceType.RSS
        ]
        async with (
            httpx.AsyncClient(timeout=20, follow_redirects=True) as feed_client,
            httpx.AsyncClient(timeout=60) as provider_client,
        ):
            provider = (
                OpenAIProvider(provider_client, api_key=api_key, model=model) if model else None
            )
            return await build_brief(configured, coverage_date, feed_client, provider=provider)

    try:
        markdown = asyncio.run(run())
        if output is None:
            typer.echo(markdown)
        else:
            output.write_text(markdown, encoding="utf-8")
    except (OSError, SentinelError, ValueError) as exc:
        typer.echo(f"Brief failed: {exc}", err=True)
        raise typer.Exit(1) from exc


if __name__ == "__main__":
    app()
