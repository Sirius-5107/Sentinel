"""Durable draft generation for Sentinel's authenticated dashboard."""

import asyncio
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
import os
from pathlib import Path
import sqlite3
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel

from sentinel.operations import record
from sentinel.services.brief import build_configured_brief


class BriefJob(BaseModel):
    """The latest recorded state of one draft generation request."""

    id: str
    day: date
    status: Literal[
        "queued", "collecting", "processing", "analyzing", "preparing", "ready", "failed"
    ]
    updated_at: datetime
    markdown: str | None = None
    error: str | None = None
    publication_url: str | None = None


def with_publication(job: BriefJob | None) -> BriefJob | None:
    """Attach the matching scheduled edition's receipt, if visible to this process."""
    path = Path(os.getenv("SENTINEL_PUBLISH_QUEUE") or "sentinel-publish.sqlite3")
    if job is None or job.status != "ready" or not path.is_file():
        return job
    try:
        parent = str(UUID(os.getenv("NOTION_PARENT_PAGE_ID", "").strip()))
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute(
                "SELECT page_url FROM deliveries WHERE parent=? AND key=? AND state='published'",
                (parent, f"Daily brief {job.day}"),
            ).fetchone()
    except (ValueError, sqlite3.Error):
        return job
    return job.model_copy(update={"publication_url": row[0]}) if row else job


class BriefJobs:
    """Keep drafts and job state across requests and browser reloads."""

    def __init__(self, path: Path) -> None:
        """Open a job store, creating it when needed."""
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS brief_jobs (
                    id TEXT PRIMARY KEY, day TEXT NOT NULL, status TEXT NOT NULL,
                    updated_at TEXT NOT NULL, markdown TEXT, error TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_brief
                ON brief_jobs ((1)) WHERE status NOT IN ('ready', 'failed');
            """)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    @staticmethod
    def _expire(db: sqlite3.Connection) -> None:
        now = datetime.now(UTC)
        db.execute(
            """UPDATE brief_jobs SET status='failed', updated_at=?, error=?
               WHERE status NOT IN ('ready', 'failed') AND updated_at < ?""",
            (
                now.isoformat(),
                "Generation was interrupted. Try again.",
                (now - timedelta(minutes=5)).isoformat(),
            ),
        )

    def request(self, day: date) -> tuple[BriefJob, bool]:
        """Claim the single generation slot or return its current job."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db)
            row = db.execute(
                "SELECT * FROM brief_jobs WHERE status NOT IN ('ready', 'failed')"
            ).fetchone()
            if row:
                return BriefJob.model_validate(dict(row)), False
            job = BriefJob(id=uuid4().hex, day=day, status="queued", updated_at=datetime.now(UTC))
            db.execute(
                "INSERT INTO brief_jobs (id, day, status, updated_at) VALUES (?, ?, ?, ?)",
                (job.id, day.isoformat(), job.status, job.updated_at.isoformat()),
            )
            return job, True

    def read(self, job_id: str) -> BriefJob | None:
        """Retrieve a job and any completed draft."""
        with self._connect() as db:
            self._expire(db)
            row = db.execute("SELECT * FROM brief_jobs WHERE id=?", (job_id,)).fetchone()
        return BriefJob.model_validate(dict(row)) if row else None

    def latest(self) -> tuple[BriefJob | None, BriefJob | None]:
        """Return the latest successful draft and any newer active or failed job."""
        with self._connect() as db:
            self._expire(db)
            draft = db.execute(
                "SELECT * FROM brief_jobs WHERE status='ready' ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            latest = db.execute(
                "SELECT * FROM brief_jobs ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        return (
            BriefJob.model_validate(dict(draft)) if draft else None,
            BriefJob.model_validate(dict(latest))
            if latest and latest["status"] != "ready"
            else None,
        )

    def _update(
        self, job_id: str, status: str, *, markdown: str | None = None, error: str | None = None
    ) -> None:
        with self._connect() as db:
            db.execute(
                """UPDATE brief_jobs SET status=?, updated_at=?, markdown=?, error=?
                   WHERE id=? AND status NOT IN ('ready', 'failed')""",
                (status, datetime.now(UTC).isoformat(), markdown, error, job_id),
            )

    async def run(self, job: BriefJob) -> None:
        """Generate a draft without publishing it."""
        try:
            async with asyncio.timeout(240):
                markdown = await build_configured_brief(
                    job.day,
                    provider=os.getenv("SENTINEL_BRIEF_PROVIDER", "openai"),
                    model=os.getenv("SENTINEL_BRIEF_MODEL") or None,
                    allow_model_fallback=True,
                    progress=lambda stage: self._update(job.id, stage),
                )
        except asyncio.CancelledError:
            self._update(job.id, "failed", error="Generation was interrupted. Try again.")
            raise
        except Exception as exc:
            record("dashboard_brief_failed", job_id=job.id, error_type=type(exc).__name__)
            self._update(
                job.id, "failed", error="Could not generate the brief. Check feeds and try again."
            )
        else:
            self._update(job.id, "ready", markdown=markdown)
