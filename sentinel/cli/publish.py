"""Queue and deliver reports through Notion."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from datetime import time as utc_time
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Annotated, Literal
from uuid import UUID

from dotenv import load_dotenv
import httpx
import typer

from sentinel.cli.knowledge import _database
from sentinel.knowledge.search import KnowledgeSearch
from sentinel.operations import record
from sentinel.publish.notion import NotionPublisher
from sentinel.publish.queue import PublishQueue
from sentinel.publish.schedule import ReportSlot, due_reports
from sentinel.research.reports import ResearchKind, build_report
from sentinel.services.brief import build_configured_brief
from sentinel_core.exceptions.base import SentinelError

app = typer.Typer(help="Queue reports and deliver them to Notion.")
QueuePath = Annotated[Path, typer.Option(help="Persistent delivery queue path.", dir_okay=False)]
_DEFAULT_QUEUE = Path("sentinel-publish.sqlite3")


def _destination(path: Path) -> tuple[str, PublishQueue]:
    load_dotenv()
    try:
        parent = str(UUID(os.getenv("NOTION_PARENT_PAGE_ID", "").strip()))
        return parent, PublishQueue(path)
    except ValueError as exc:
        typer.echo("Set NOTION_PARENT_PAGE_ID to the destination page UUID.", err=True)
        raise typer.Exit(1) from exc
    except sqlite3.Error as exc:
        typer.echo(f"Could not open the delivery queue: {exc}", err=True)
        raise typer.Exit(1) from exc


@app.command()
def enqueue(
    key: str,
    report: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    queue: QueuePath = _DEFAULT_QUEUE,
) -> None:
    """Queue reviewed Markdown under a stable report key."""
    parent, deliveries = _destination(queue)
    try:
        inserted = deliveries.enqueue(parent, key, report.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, sqlite3.Error) as exc:
        typer.echo(f"Could not queue the report: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo("Queued." if inserted else "That report key is already queued or recorded.")


@app.command()
def status(queue: QueuePath = _DEFAULT_QUEUE) -> None:
    """Show receipts, retry times, and failures for this destination."""
    parent, deliveries = _destination(queue)
    typer.echo(json.dumps(deliveries.status(parent), indent=2))


@app.command()
def check(queue: QueuePath = _DEFAULT_QUEUE) -> None:
    """Exit unsuccessfully on a missed daily deadline or a failed delivery."""
    parent, deliveries = _destination(queue)
    rows = {row["key"]: row for row in deliveries.status(parent)}
    now = datetime.now(UTC)
    day = now.date() if now.time() >= utc_time(7, 30) else now.date() - timedelta(days=1)
    daily_key = f"Daily brief {day - timedelta(days=1)}"
    daily_missing = rows.get(daily_key, {}).get("state") != "published"
    failures = sum(row["state"] in ("failed", "review") for row in rows.values())
    record("publication_check", daily_missing=daily_missing, failed_deliveries=failures)
    if daily_missing or failures:
        raise typer.Exit(1)


@app.command()
def recheck(key: str, queue: QueuePath = _DEFAULT_QUEUE) -> None:
    """Queue a fresh lookup for an uncertain delivery."""
    parent, deliveries = _destination(queue)
    if not deliveries.restart(parent, key, uncertain=True):
        typer.echo("No delivery awaiting review matches this key.", err=True)
        raise typer.Exit(1)


@app.command()
def retry(key: str, queue: QueuePath = _DEFAULT_QUEUE) -> None:
    """Retry a failed report after correcting its configuration."""
    parent, deliveries = _destination(queue)
    if not deliveries.restart(parent, key, uncertain=False):
        typer.echo(
            "No failed delivery matches this key. Use recheck for uncertain writes.", err=True
        )
        raise typer.Exit(1)


def _generate(
    slot: ReportSlot,
    sources: Path,
    model: str | None = None,
    provider: Literal["openai", "ollama"] = "openai",
) -> str:
    if slot.weekly:
        with _database(command="Weekly outlook", require_postgres=False) as sessions:
            return build_report(KnowledgeSearch(sessions), ResearchKind.WEEKLY, as_of=slot.day)

    return asyncio.run(
        build_configured_brief(
            slot.day, sources=sources, provider=provider, model=model, allow_model_fallback=True
        )
    )


@app.command()
def run(
    queue: QueuePath = _DEFAULT_QUEUE,
    once: Annotated[bool, typer.Option(help="Process one cycle and exit.")] = False,
    scheduled: Annotated[
        bool, typer.Option(help="Also generate the latest scheduled reports.")
    ] = False,
    sources: Annotated[Path, typer.Option(dir_okay=False)] = Path("configs/sources.yaml"),
    model: Annotated[
        str | None,
        typer.Option(envvar="SENTINEL_BRIEF_MODEL", help="Model for scheduled daily briefs."),
    ] = None,
    provider: Annotated[
        Literal["openai", "ollama"], typer.Option(envvar="SENTINEL_BRIEF_PROVIDER")
    ] = "openai",
) -> None:
    """Deliver reports and, when enabled, generate due scheduled publications."""
    parent, deliveries = _destination(queue)
    token = os.getenv("NOTION_API_KEY", "").strip()
    if not token:
        typer.echo("Set NOTION_API_KEY to run the publishing worker.", err=True)
        raise typer.Exit(1)
    with httpx.Client(timeout=30) as client:
        publisher = NotionPublisher(client, token, parent)
        while True:
            failed = False
            if scheduled:
                for slot in due_reports(datetime.now(UTC)):
                    if not deliveries.contains(parent, slot.key):
                        started = time.perf_counter()
                        try:
                            deliveries.enqueue(
                                parent, slot.key, _generate(slot, sources, model, provider)
                            )
                        except (OSError, ValueError, SentinelError, typer.Exit) as exc:
                            failed = True
                            typer.echo(f"Could not generate {slot.key}: {exc}", err=True)
                            record(
                                "report_generation",
                                key=slot.key,
                                outcome="error",
                                duration_ms=round((time.perf_counter() - started) * 1000),
                            )
                            continue
                        record(
                            "report_generation",
                            key=slot.key,
                            outcome="queued",
                            duration_ms=round((time.perf_counter() - started) * 1000),
                        )
                    deliveries.deliver_one(publisher, key=slot.key)
            for _ in range(10):
                if not deliveries.deliver_one(publisher):
                    break
            if once:
                if failed:
                    raise typer.Exit(1)
                return
            record("publisher_cycle", generation_failed=failed)
            time.sleep(30)
