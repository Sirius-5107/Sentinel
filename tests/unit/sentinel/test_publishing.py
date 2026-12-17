"""Test persistent deliveries against a simulated Notion API."""

from datetime import UTC, date, datetime
import json
from uuid import uuid4

import httpx
import pytest
from typer.testing import CliRunner

from sentinel.cli import app
from sentinel.cli import publish as publish_cli
from sentinel.publish.notion import NotionPublisher
from sentinel.publish.queue import PublishQueue
from sentinel.publish.schedule import due_reports


@pytest.mark.parametrize("page_created", [True, False])
def test_uncertain_creation_never_sends_a_second_post(tmp_path, page_created: bool) -> None:
    parent = str(uuid4())
    page_id = str(uuid4())
    key = "Weekly outlook through 2026-11-22"
    title = f"Sentinel · {key}"
    markdown = "## Evidence\n\n- [Source](https://example.org/filing)"
    posts = 0

    def notion(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        assert request.headers["Notion-Version"] == "2026-12-01"
        if request.method == "POST":
            posts += 1
            data = json.loads(request.content)
            assert data["properties"]["title"]["title"][0]["text"]["content"] == title
            assert data["parent"]["page_id"] == parent
            assert data["markdown"] == markdown
            raise httpx.ReadTimeout("Response lost", request=request)
        assert request.url.path == f"/v1/blocks/{parent}/children"
        if posts and page_created:
            if "start_cursor" not in request.url.params:
                return httpx.Response(200, json={"results": [], "next_cursor": "page2"})
            return httpx.Response(
                200, json={"results": [{"id": page_id, "child_page": {"title": title}}]}
            )
        return httpx.Response(200, json={"results": []})

    path = tmp_path / "delivery.sqlite3"
    with httpx.Client(transport=httpx.MockTransport(notion)) as client:
        publisher = NotionPublisher(client, "fixture-token", parent)
        queue = PublishQueue(path)
        assert queue.enqueue(parent, key, markdown)
        assert queue.deliver_one(publisher, now=1000)
        queue = PublishQueue(path)
        assert not queue.enqueue(parent, key, "Later report")
        assert not queue.deliver_one(publisher, now=1029)
        for retry_time in (1030, 1090, 1210, 1450, 1930):
            queue.deliver_one(publisher, now=retry_time)
        assert posts == 1
        receipt = queue.status(parent)[0]
        if page_created:
            assert receipt["state"] == "published"
            assert str(receipt["page_url"]).endswith(page_id.replace("-", ""))
        else:
            assert receipt["state"] == "review"
            assert queue.restart(parent, key, uncertain=True)
            assert queue.deliver_one(publisher, now=3000)
            assert posts == 1


def test_definite_rate_limit_retries_after_notions_delay(tmp_path) -> None:
    parent = str(uuid4())
    posts = 0

    def notion(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.method == "GET":
            return httpx.Response(200, json={"results": []})
        posts += 1
        if posts == 1:
            return httpx.Response(429, headers={"Retry-After": "90"})
        return httpx.Response(200, json={"id": str(uuid4()), "url": "https://notion.so/report"})

    queue = PublishQueue(tmp_path / "publishing.sqlite3")
    assert queue.enqueue(parent, "Daily brief", "Report")
    with httpx.Client(transport=httpx.MockTransport(notion)) as client:
        publisher = NotionPublisher(client, "token", parent)
        assert queue.deliver_one(publisher, now=1000)
        assert queue.enqueue(parent, "Another report", "Later")
        assert not queue.deliver_one(publisher, now=1089, key="Another report")
        assert not queue.deliver_one(publisher, now=1089)
        assert queue.deliver_one(publisher, now=1090, key="Daily brief")
    receipt = next(row for row in queue.status(parent) if row["key"] == "Daily brief")
    assert receipt["state"] == "published"
    assert posts == 2


def test_utc_schedule_uses_completed_report_periods() -> None:
    daily, weekly = due_reports(datetime(2026, 11, 23, 6, 59, tzinfo=UTC))
    assert daily.day == date(2026, 11, 21)
    assert weekly.day == date(2026, 11, 16)
    _, weekly = due_reports(datetime(2026, 11, 23, 7, tzinfo=UTC))
    assert weekly.key == "Weekly outlook through 2026-11-22"
    assert weekly.day == date(2026, 11, 23)
    daily, _ = due_reports(datetime(2026, 11, 23, 7, 25, tzinfo=UTC))
    assert daily.day == date(2026, 11, 22)


def test_manual_retry_after_credentials_are_corrected(tmp_path) -> None:
    parent = str(uuid4())
    posts = 0

    def notion(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.headers["Authorization"] == "Bearer expired":
            return httpx.Response(401)
        if request.method == "GET":
            return httpx.Response(200, json={"results": []})
        posts += 1
        if posts == 1:
            raise httpx.ConnectTimeout("Before sending", request=request)
        return httpx.Response(200, json={"id": str(uuid4()), "url": "https://notion.so/report"})

    queue = PublishQueue(tmp_path / "retry.sqlite3")
    assert queue.enqueue(parent, "Report", "Original report")
    with httpx.Client(transport=httpx.MockTransport(notion)) as client:
        assert queue.deliver_one(NotionPublisher(client, "expired", parent), now=1000)
        assert queue.status(parent)[0]["state"] == "failed"
        assert queue.restart(parent, "Report", uncertain=False)
        publisher = NotionPublisher(client, "new-token", parent)
        assert queue.deliver_one(publisher, now=1001)
        assert queue.deliver_one(publisher, now=1031)
    assert queue.status(parent)[0]["state"] == "published"


def test_scheduled_cli_prioritizes_both_due_reports_and_replays_safely(
    tmp_path, monkeypatch
) -> None:
    parent = str(uuid4())
    path = tmp_path / "scheduled.sqlite3"
    queue = PublishQueue(path)
    assert queue.enqueue(parent, "Backlog report", "Manual report")
    slots = due_reports(datetime(2026, 11, 23, 7, 25, tzinfo=UTC))
    posts: list[str] = []

    def notion(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"results": []})
        page = json.loads(request.content)
        posts.append(page["properties"]["title"]["title"][0]["text"]["content"])
        return httpx.Response(200, json={"id": str(uuid4()), "url": "https://notion.so/report"})

    create_client = httpx.Client
    monkeypatch.setattr(
        publish_cli.httpx,
        "Client",
        lambda **_: create_client(transport=httpx.MockTransport(notion)),
    )
    monkeypatch.setattr(publish_cli, "due_reports", lambda _: slots)
    calls = []

    def generate(slot, _, model, provider):
        calls.append((slot.key, model, provider))
        return f"# {slot.key}"

    monkeypatch.setattr(publish_cli, "_generate", generate)
    monkeypatch.setenv("NOTION_PARENT_PAGE_ID", parent)
    monkeypatch.setenv("NOTION_API_KEY", "fixture-token")

    class Deadline(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 23, 7, 30, tzinfo=UTC)

    monkeypatch.setattr(publish_cli, "datetime", Deadline)
    runner = CliRunner()
    check = ["publish", "check", "--queue", str(path)]
    assert runner.invoke(app, check).exit_code == 1
    for _ in range(2):
        result = runner.invoke(
            app,
            [
                "publish",
                "run",
                "--once",
                "--scheduled",
                "--queue",
                str(path),
                "--model",
                "fixture",
                "--provider",
                "ollama",
            ],
        )
        assert result.exit_code == 0, result.output
    assert posts == [
        f"Sentinel · {slots[0].key}",
        f"Sentinel · {slots[1].key}",
        "Sentinel · Backlog report",
    ]
    assert all(row["state"] == "published" for row in queue.status(parent))
    assert runner.invoke(app, check).exit_code == 0
    assert calls == [(slot.key, "fixture", "ollama") for slot in slots]
