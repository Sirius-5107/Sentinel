"""Local commands for the FOMC event study."""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
import os
from pathlib import Path
import sqlite3
from typing import Annotated

import httpx
import typer

from sentinel.research import cross_asset as cross
from sentinel.research import cross_asset_data as cross_data
from sentinel.research import refresh as market_refresh
from sentinel.research.fomc import prices, twelve_data
from sentinel.research.fomc.study import Dataset, Horizon, Ticker, as_csv, calculate

app = typer.Typer(no_args_is_help=True, help="Run the scheduled FOMC event study.")


def _run[T](operation: Callable[[], T]) -> T:
    try:
        return operation()
    except (OSError, sqlite3.Error, ValueError, LookupError) as exc:
        typer.echo(f"Quant study: {exc}", err=True)
        raise typer.Exit(1) from exc


def _confirm_use(permitted: bool) -> None:
    if not permitted:
        raise typer.BadParameter(
            "Confirm the source allows local storage, display, and CSV export of returns.",
            param_hint="--local-use-permitted",
        )


@app.command()
def import_prices(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    source: Annotated[str, typer.Option(help="Provider and source or permission reference.")],
    local_use_permitted: Annotated[bool, typer.Option()] = False,
    show_closes: Annotated[
        bool, typer.Option(help="Also permit displaying/exporting input closes.")
    ] = False,
) -> None:
    """Import an adjusted-close CSV and activate the resulting local snapshot."""
    _confirm_use(local_use_permitted)
    info = _run(
        lambda: prices.activate(prices.snapshot_path(), prices.read_csv(file), source, show_closes)
    )
    typer.echo(f"Activated historical snapshot {info.id}")


@app.command()
def fetch_prices(
    reference: Annotated[Path, typer.Option(exists=True, dir_okay=False)],
    reference_source: Annotated[
        str, typer.Option(help="Provenance of the independent price check.")
    ],
    permission_reference: Annotated[
        str, typer.Option(help="Twelve Data usage permission reference.")
    ],
    basic_confirmed: Annotated[
        bool, typer.Option(help="Use a free Twelve Data Basic key.")
    ] = False,
    local_use_permitted: Annotated[bool, typer.Option()] = False,
    show_closes: Annotated[
        bool, typer.Option(help="Also permit displaying/exporting input closes.")
    ] = False,
) -> None:
    """Backfill all four ETFs after verifying coverage, adjustments, and usage terms."""
    _confirm_use(local_use_permitted)
    if not basic_confirmed:
        raise typer.BadParameter(
            "Confirm the credentials belong to the free tier.", param_hint="--basic-confirmed"
        )
    if not reference_source.strip() or not permission_reference.strip():
        raise typer.BadParameter("Provide the reference provenance and provider usage permission.")
    key = os.getenv("TWELVE_DATA_API_KEY", "").strip()
    if not key:
        raise typer.BadParameter("Set TWELVE_DATA_API_KEY or use quant import-prices.")

    def backfill() -> str:
        check = prices.read_csv(reference)
        with httpx.Client(headers={"Authorization": f"apikey {key}"}, timeout=30) as client:
            adjusted = twelve_data.fetch(client, check)
        source = (
            f"Twelve Data Basic time_series (adjust=all). Adjustment check: {reference_source}. "
            f"Usage permission: {permission_reference}."
        )
        return prices.activate(prices.snapshot_path(), adjusted, source, show_closes).id

    typer.echo(f"Activated historical snapshot {_run(backfill)}")


@app.command()
def fomc(
    ticker: Annotated[Ticker, typer.Option()] = Ticker.SPY,
    horizon: Annotated[Horizon, typer.Option()] = Horizon.FULL_1,
    year: Annotated[int | None, typer.Option(min=2021, max=2025)] = None,
    demo: Annotated[bool, typer.Option(help="Use clearly labeled synthetic prices.")] = False,
    snapshot_id: Annotated[
        str | None, typer.Option(help="Pin a previously imported snapshot.")
    ] = None,
    csv: Annotated[bool, typer.Option(help="Write the filtered CSV to stdout.")] = False,
) -> None:
    """Summarize returns or export individual FOMC observations."""
    dataset = Dataset.DEMO if demo else Dataset.HISTORICAL
    snapshot = _run(lambda: prices.load(prices.snapshot_path(), dataset, snapshot_id))
    report = calculate(ticker, horizon, year, dataset, snapshot)
    typer.echo(as_csv(report) if csv else report.model_dump_json(indent=2), nl=not csv)


class PublicFeed(StrEnum):
    """Official datasets available for automated historical import."""

    ALL = "all"
    TREASURY = "treasury"
    BRENT = "brent"
    FX = "fx"
    FILINGS = "filings"
    CREDIT = "credit"


@app.command()
def backfill_markets(feed: Annotated[PublicFeed, typer.Option()] = PublicFeed.ALL) -> None:
    """Ingest public historical market data and curated ARCC filings."""
    snapshot_id = _run(lambda: cross_data.update(series=cross_data.fetch_public(feed)))
    typer.echo(f"Cross-asset snapshot {snapshot_id}")


@app.command()
def refresh() -> None:
    """Refresh the official US release calendar and Treasury observations."""
    outcomes = _run(market_refresh.refresh)
    for source, state in outcomes.items():
        typer.echo(f"{source}: {state.error or 'updated'}")
    if any(outcome.error for outcome in outcomes.values()):
        raise typer.Exit(1)


@app.command()
def import_series(
    series: cross.Series,
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    source: Annotated[str, typer.Option()],
    source_url: Annotated[str, typer.Option()],
    local_use_permitted: Annotated[bool, typer.Option()] = False,
    show_inputs: Annotated[bool, typer.Option()] = False,
) -> None:
    """Import a native-calendar market or disclosure series from a permitted source."""
    _confirm_use(local_use_permitted)
    snapshot_id = _run(
        lambda: cross_data.update(
            series={series: cross_data.series_csv(series, file, source, source_url, show_inputs)}
        )
    )
    typer.echo(f"Cross-asset snapshot {snapshot_id}")


@app.command()
def import_releases(
    family: cross.Family,
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
) -> None:
    """Replace the imported portion of a release catalogue with sourced timestamps."""
    if family == cross.Family.FOMC:
        raise typer.BadParameter("The scheduled FOMC catalogue is curated in the repository.")
    snapshot_id = _run(lambda: cross_data.update(events={family: cross_data.event_csv(file)}))
    typer.echo(f"Cross-asset snapshot {snapshot_id}")


@app.command()
def cross_study(
    view: Annotated[cross.View, typer.Option()] = cross.View.RATES,
    family: Annotated[cross.Family, typer.Option()] = cross.Family.FOMC,
    year: Annotated[int | None, typer.Option(min=2021, max=9999)] = None,
    observations: Annotated[int, typer.Option()] = 1,
    snapshot_id: Annotated[str | None, typer.Option()] = None,
    csv: Annotated[bool, typer.Option()] = False,
) -> None:
    """Return one- or five-observation reactions, with independent timing by instrument."""
    if observations not in {1, 5}:
        raise typer.BadParameter("Choose 1 or 5 observations.", param_hint="--observations")
    key, snapshot = _run(lambda: cross_data.load(snapshot_id))
    report = cross.calculate(key, snapshot, view, family, observations, year)
    typer.echo(cross.export(report) if csv else report.model_dump_json(indent=2), nl=not csv)
