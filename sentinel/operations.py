"""Structured service events for the deployment's log collector."""

from datetime import UTC, datetime
import json
import sys


def record(event: str, **fields: object) -> None:
    """Write a JSON line containing only explicitly selected fields."""
    print(
        json.dumps({"time": datetime.now(UTC).isoformat(), "event": event, **fields}),
        file=sys.stderr,
        flush=True,
    )
