"""Generate local Markdown research reports."""

from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from sentinel.cli.knowledge import Limit, _database
from sentinel.knowledge.search import KnowledgeSearch
from sentinel.research.reports import ResearchKind, build_report

app = typer.Typer(help="Generate source-linked research reports.")
AsOf = Annotated[str | None, typer.Option(help="UTC date (YYYY-MM-DD). Defaults to today.")]
Output = Annotated[Path | None, typer.Option(dir_okay=False, help="Save Markdown to this file.")]
Days = Annotated[int, typer.Option(min=1, max=366, help="Number of UTC days to review.")]


class Frequency(StrEnum):
    """Supported periods for an outlook."""

    WEEKLY = "weekly"
    MONTHLY = "monthly"


def _write(
    kind: ResearchKind,
    *,
    as_of: str | None,
    output: Path | None,
    limit: int,
    identifier: str | None = None,
    days: int = 90,
) -> None:
    try:
        day = date.fromisoformat(as_of) if as_of else datetime.now(UTC).date()
    except ValueError as exc:
        raise typer.BadParameter("Expected YYYY-MM-DD.", param_hint="--as-of") from exc
    with _database(command="Research", require_postgres=False) as sessions:
        markdown = build_report(
            KnowledgeSearch(sessions),
            kind,
            as_of=day,
            identifier=identifier,
            days=days,
            limit=limit,
        )
    if output is None:
        typer.echo(markdown, nl=False)
        return
    try:
        output.write_text(markdown, encoding="utf-8")
    except OSError as exc:
        typer.echo(f"Could not write report: {exc}", err=True)
        raise typer.Exit(1) from exc


@app.command()
def dossier(
    company: str, as_of: AsOf = None, days: Days = 90, limit: Limit = 20, output: Output = None
) -> None:
    """Build a dossier for a company by exact name, ticker, or ID."""
    _write(
        ResearchKind.DOSSIER, identifier=company, as_of=as_of, days=days, limit=limit, output=output
    )


@app.command()
def theme(
    name: str, as_of: AsOf = None, days: Days = 90, limit: Limit = 20, output: Output = None
) -> None:
    """Build a report for a theme by exact name or ID."""
    _write(ResearchKind.THEME, identifier=name, as_of=as_of, days=days, limit=limit, output=output)


@app.command()
def sector(
    name: str, as_of: AsOf = None, days: Days = 90, limit: Limit = 20, output: Output = None
) -> None:
    """Review developments in a sector such as technology or financials."""
    _write(ResearchKind.SECTOR, identifier=name, as_of=as_of, days=days, limit=limit, output=output)


@app.command()
def outlook(
    frequency: Frequency, as_of: AsOf = None, limit: Limit = 20, output: Output = None
) -> None:
    """Build an outlook from the last completed UTC calendar week or month."""
    kind = ResearchKind.WEEKLY if frequency == Frequency.WEEKLY else ResearchKind.MONTHLY
    _write(kind, as_of=as_of, limit=limit, output=output)
