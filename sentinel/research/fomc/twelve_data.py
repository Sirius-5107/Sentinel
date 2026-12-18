"""Opt-in Twelve Data backfill with explicit coverage and adjustment checks."""

from __future__ import annotations

from collections.abc import Iterator
from itertools import pairwise
from typing import Literal

import httpx

from sentinel.research.fomc.prices import validate
from sentinel.research.fomc.study import PRICE_END, PRICE_START, Prices, Ticker, sessions

ENDPOINT = "https://api.twelvedata.com/time_series"


def _bars(
    client: httpx.Client, ticker: Ticker, adjustment: Literal["all", "none"]
) -> Iterator[dict[str, str]]:
    try:
        response = client.get(
            ENDPOINT,
            params={
                "symbol": ticker,
                "interval": "1day",
                "adjust": adjustment,
                "start_date": PRICE_START.isoformat(),
                "end_date": PRICE_END.isoformat(),
            },
        )
        response.raise_for_status()
        payload = response.json()
        metadata = payload["meta"]
        if metadata["symbol"] != ticker or metadata["currency"] != "USD":
            raise ValueError("Unexpected ticker or currency.")
        records = [
            {"ticker": ticker, "session": value["datetime"], "adjusted_close": value["close"]}
            for value in payload["values"]
        ]
    except (httpx.HTTPError, TypeError, KeyError, ValueError) as exc:
        raise ValueError(
            f"Twelve Data did not return a usable {ticker} series. Check the Basic "
            "key, historical access, and quota, or use CSV import."
        ) from exc
    yield from records


def fetch(client: httpx.Client, reference: Prices) -> Prices:
    """Require complete coverage and an independent adjustment check for each ETF."""
    expected = [day for day in sessions().days if PRICE_START <= day <= PRICE_END]
    checks = {
        ticker: [
            (start, end)
            for start, end in pairwise(expected)
            if start in reference[ticker] and end in reference[ticker]
        ]
        for ticker in Ticker
    }
    for ticker, pairs in checks.items():
        if not pairs:
            raise ValueError(
                f"Provide adjacent reference closes that bracket a {ticker} distribution."
            )

    # Four adjusted and four unadjusted requests use one Basic minute's documented quota.
    adjusted = validate(row for ticker in Ticker for row in _bars(client, ticker, "all"))
    for ticker, series in adjusted.items():
        missing = len(set(expected) - series.keys())
        if missing:
            raise ValueError(f"Twelve Data is missing {missing} {ticker} sessions. Use CSV import.")
    raw = validate(row for ticker in Ticker for row in _bars(client, ticker, "none"))
    for ticker, pairs in checks.items():
        matches = False
        for start, end in pairs:
            if start not in raw[ticker] or end not in raw[ticker]:
                continue
            target = reference[ticker][end] / reference[ticker][start]
            result = adjusted[ticker][end] / adjusted[ticker][start]
            unadjusted = raw[ticker][end] / raw[ticker][start]
            error = abs(result - target)
            if (
                abs(result - unadjusted) >= 0.0001
                and error <= 0.0003
                and error < abs(unadjusted - target)
            ):
                matches = True
                break
        if not matches:
            raise ValueError(
                f"Could not verify {ticker} cash-distribution adjustments. Use CSV import."
            )
    return adjusted
