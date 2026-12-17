"""UTC slots for recurring reports."""

from datetime import UTC, date, datetime, time, timedelta
from typing import NamedTuple


class ReportSlot(NamedTuple):
    """One report that is due and its generator date."""

    key: str
    day: date
    weekly: bool


def due_reports(now: datetime) -> tuple[ReportSlot, ReportSlot]:
    """Find the most recent daily and weekly slots, including after restarts."""
    now = now.astimezone(UTC)
    day = now.date()
    daily_slot = day if now.time() >= time(7, 25) else day - timedelta(days=1)
    coverage = daily_slot - timedelta(days=1)
    monday = day - timedelta(days=day.weekday())
    if now < datetime.combine(monday, time(7), UTC):
        monday -= timedelta(days=7)
    return (
        ReportSlot(f"Daily brief {coverage}", coverage, False),
        ReportSlot(f"Weekly outlook through {monday - timedelta(days=1)}", monday, True),
    )
