"""Durable local delivery queue with conservative recovery after ambiguous writes."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from sentinel.operations import record
from sentinel.publish.notion import NotionError, NotionPublisher

_MAX_ATTEMPTS = 6
_LEASE = 300


@dataclass(frozen=True)
class Job:
    """A claimed report and its delivery state."""

    key: str
    markdown: str
    attempts: int
    uncertain: bool
    claim: str


class PublishQueue:
    """Store publication state across worker restarts."""

    def __init__(self, path: Path) -> None:
        """Open or initialize a queue file."""
        self.path = path
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS deliveries (
                    parent TEXT NOT NULL, key TEXT NOT NULL, markdown TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    due REAL NOT NULL DEFAULT 0, uncertain INTEGER NOT NULL DEFAULT 0,
                    page_url TEXT, error TEXT, claim TEXT,
                    PRIMARY KEY (parent, key)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS delivery_pauses (parent TEXT PRIMARY KEY, until REAL)
            """)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def enqueue(self, parent: str, key: str, markdown: str) -> bool:
        """Store the first version of a logical report for a destination."""
        if not key or len(key) > 160 or key != key.strip() or not key.isprintable():
            raise ValueError("Use a printable publication key of 1 to 160 characters.")
        if not markdown.strip() or len(markdown.encode("utf-8")) > 400_000:
            raise ValueError("The report must contain between 1 and 400,000 UTF-8 bytes.")
        with self._connect() as db:
            return (
                db.execute(
                    "INSERT OR IGNORE INTO deliveries (parent, key, markdown) VALUES (?, ?, ?)",
                    (parent, key, markdown),
                ).rowcount
                == 1
            )

    def contains(self, parent: str, key: str) -> bool:
        """Check whether a scheduled report already has a queue entry."""
        with self._connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM deliveries WHERE parent = ? AND key = ?", (parent, key)
                ).fetchone()
                is not None
            )

    def status(self, parent: str) -> list[dict[str, object]]:
        """Return delivery metadata without including report bodies."""
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    """
                SELECT key, state, attempts, uncertain, due, page_url, error
                FROM deliveries WHERE parent = ? ORDER BY key
            """,
                    (parent,),
                )
            ]

    def restart(self, parent: str, key: str, *, uncertain: bool) -> bool:
        """Resume a failed delivery or check for an uncertain page again."""
        with self._connect() as db:
            return (
                db.execute(
                    """
                UPDATE deliveries SET state = 'pending', due = 0, claim = NULL,
                    attempts = 0, error = NULL
                WHERE parent = ? AND key = ? AND state = ? AND uncertain = ?
            """,
                    (parent, key, "review" if uncertain else "failed", uncertain),
                ).rowcount
                == 1
            )

    def _claim(self, parent: str, now: float, key: str | None) -> Job | None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """
                SELECT key, markdown, attempts, uncertain FROM deliveries
                WHERE parent = ? AND state = 'pending' AND due <= ?
                  AND NOT EXISTS (
                    SELECT 1 FROM delivery_pauses WHERE parent = deliveries.parent AND until > ?
                  )
                  AND (? IS NULL OR key = ?) ORDER BY due, key LIMIT 1
            """,
                (parent, now, now, key, key),
            ).fetchone()
            if row is None:
                return None
            attempts = int(row["attempts"]) + 1
            claim = uuid4().hex
            db.execute(
                "UPDATE deliveries SET attempts = ?, due = ?, claim = ? "
                "WHERE parent = ? AND key = ?",
                (attempts, now + _LEASE, claim, parent, row["key"]),
            )
            return Job(row["key"], row["markdown"], attempts, bool(row["uncertain"]), claim)

    def _mark_create(self, parent: str, job: Job) -> bool:
        with self._connect() as db:
            return (
                db.execute(
                    """
                UPDATE deliveries SET uncertain = 1
                WHERE parent = ? AND key = ? AND claim = ? AND uncertain = 0
            """,
                    (parent, job.key, job.claim),
                ).rowcount
                == 1
            )

    def _finish(
        self,
        parent: str,
        job: Job,
        *,
        state: str,
        due: float = 0,
        uncertain: bool = False,
        url: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._connect() as db:
            db.execute(
                """
                UPDATE deliveries SET state = ?, due = ?, uncertain = ?, page_url = ?, error = ?
                WHERE parent = ? AND key = ? AND claim = ?
            """,
                (state, due, uncertain, url, error, parent, job.key, job.claim),
            )

    def deliver_one(
        self, publisher: NotionPublisher, *, now: float | None = None, key: str | None = None
    ) -> bool:
        """Deliver one due report or reconcile its uncertain previous attempt."""
        clock = time.time() if now is None else now
        parent = publisher.parent
        job = self._claim(parent, clock, key)
        if job is None:
            return False
        started = time.perf_counter()
        title = f"Sentinel · {job.key}"
        outcome = "error"
        try:
            url = publisher.find(title)
            if url is None:
                if job.uncertain:
                    raise NotionError(
                        "Awaiting confirmation of the previous write.", retryable=True
                    )
                if not self._mark_create(parent, job):
                    return True
                url = publisher.create(title, job.markdown)
        except NotionError as exc:
            uncertain = job.uncertain or exc.uncertain
            retry = exc.retryable and job.attempts < _MAX_ATTEMPTS
            delay = max(30 * 2 ** min(job.attempts - 1, 5), exc.delay)
            finished_at = time.time() if now is None else now
            if exc.delay:
                with self._connect() as db:
                    db.execute(
                        """
                        INSERT INTO delivery_pauses (parent, until) VALUES (?, ?)
                        ON CONFLICT (parent) DO UPDATE SET until = max(until, excluded.until)
                    """,
                        (parent, finished_at + exc.delay),
                    )
            self._finish(
                parent,
                job,
                state="pending" if retry else ("review" if uncertain else "failed"),
                due=finished_at + delay if retry else 0,
                uncertain=uncertain,
                error=str(exc),
            )
        else:
            self._finish(parent, job, state="published", url=url)
            outcome = "published"
        record(
            "publication_attempt",
            key=job.key,
            attempt=job.attempts,
            outcome=outcome,
            duration_ms=round((time.perf_counter() - started) * 1000),
        )
        return True
