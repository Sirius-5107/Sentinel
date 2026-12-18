"""Exercise the daily brief from feed download through source-linked rendering."""

from datetime import date
import json
import re
from uuid import uuid4

import httpx
from pydantic import HttpUrl
import pytest

from sentinel.collector.scraper import StaticHTMLCollector
from sentinel.config.loaders import load_sources
from sentinel.intelligence.ollama_provider import OllamaProvider
from sentinel.intelligence.openai_provider import OpenAIProvider
from sentinel.services.brief import build_brief
from sentinel_core.exceptions.base import IntelligenceError


def test_article_extraction_prefers_body_over_related_content() -> None:
    html = """
    <article>
      <div class="articleBody">The central bank announced a policy decision.
        Its statement outlined the latest inflation outlook.</div>
      <p>Top trending stocks: Unrelated Corp, Another Corp</p>
    </article>
    """
    text = StaticHTMLCollector().extract_article_text(html)
    assert text and "central bank announced" in text
    assert "Unrelated Corp" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["valid", "bad_schema", "unknown_citation", "fallback"])
async def test_brief_filters_utc_date_and_preserves_provider_evidence(output: str) -> None:
    source = load_sources("configs/brief-demo.yaml")[0].model_copy(
        update={"url": HttpUrl("https://example.com/rss")}
    )
    broken = source.model_copy(
        update={"id": uuid4(), "name": "Broken feed", "url": HttpUrl("https://example.org/rss")}
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "example.org":
            return httpx.Response(503)
        if request.url.host == "api.openai.com":
            assert request.headers["Authorization"] == "Bearer test-key"
            prompt = json.loads(request.content)["messages"][0]["content"]
            assert "A late release" not in prompt
            assert "2026-11-18T23:55:00+00:00" in prompt
            assert "Evidence level: article text" in prompt
            article_id = re.findall(r"^ID: (.+)$", prompt, re.MULTILINE)[0]
            event = {
                "title": "Provider synthesis",
                "summary": "The Federal Reserve released minutes describing its discussion "
                "of monetary policy at the preceding committee meeting.",
                "asset_class": "macro",
                "region": "us",
                "severity": "medium",
                "sentiment": "neutral",
                "sentiment_confidence": 0.5,
                "importance_score": 4,
                "importance_confidence": 0.5,
                "occurred_at": "2026-11-18T23:55:00Z",
                "source_article_ids": [article_id],
                "analysis": {
                    "market_relevance": "The minutes add detail to the committee's policy debate.",
                    "affected_companies": ["Fictitious Company"],
                    "uncertainty": "The minutes record views from a prior meeting.",
                    "outlier_reason": None,
                },
            }
            if output in ("bad_schema", "fallback"):
                event["asset_class"] = "unknown_class"
            if output == "unknown_citation":
                event["source_article_ids"] = [str(uuid4())]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": json.dumps(event)}}
                    ]
                },
            )
        assert "Authorization" not in request.headers
        if request.url.path == "/minutes":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                text="<article><p>"
                + ("The Federal Reserve discussed monetary policy and published its minutes. " * 6)
                + "</p></article>",
            )
        return httpx.Response(
            200,
            text="""<rss version="2.0"><channel><title>Fixture</title>
            <item><title>Malformed entry</title><guid>urn:bad-link</guid></item>
            <item><title>Federal Reserve publishes minutes</title>
            <link>https://example.com/minutes</link>
            <pubDate>Wed, 18 Nov 2026 23:55:00 GMT</pubDate></item>
            <item><title>A late release</title><link>https://example.com/late</link>
            <pubDate>Thu, 19 Nov 2026 00:05:00 GMT</pubDate></item>
            </channel></rss>""",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = OpenAIProvider(client, api_key="test-key", model="test-model")
        if output in ("bad_schema", "unknown_citation"):
            with pytest.raises(IntelligenceError, match=r"event schema|not present"):
                await build_brief([source], date(2026, 11, 18), client, provider=provider)
            return
        brief = await build_brief(
            [source, broken],
            date(2026, 11, 18),
            client,
            provider=provider,
            allow_model_fallback=output == "fallback",
        )
    if output == "valid":
        assert "### Provider synthesis" in brief
        assert "Why it matters (interpretation)" in brief
        assert "Fictitious Company" not in brief
    else:
        assert "Evidence-only brief" in brief
        assert "Model analysis was unavailable or failed validation." in brief
        assert "Provider synthesis" not in brief
    assert "[Federal Reserve publishes minutes](https://example.com/minutes)" in brief
    assert "Coverage incomplete. Feed errors: Broken feed." in brief
    assert "https://example.com/late" not in brief


@pytest.mark.asyncio
async def test_evidence_only_brief_renders_sections_once_and_marks_sparse_dates() -> None:
    source = load_sources("configs/brief-demo.yaml")[0].model_copy(
        update={"url": HttpUrl("https://example.com/rss")}
    )
    overlapping_feed = source.model_copy(
        update={
            "id": uuid4(),
            "name": "Overlapping feed",
            "url": HttpUrl("https://example.com/overlap"),
        }
    )
    headlines = [
        "Federal Reserve announces policy rate decision",
        "NASDAQ equity earnings rise at Example Company",
        "India Nifty equities close higher",
        "Anthropic orders Nvidia chips",
        "Private credit lender reports loan defaults",
        "Private equity group raises a new fund",
        "Two banks confirm a merger",
    ]
    items = "".join(
        f"<item><title>{title}</title><link>https://example.com/story/{index}</link>"
        "<pubDate>Wed, 18 Nov 2026 23:55:00 GMT</pubDate></item>"
        for index, title in enumerate(headlines)
    )

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "example.com", "Article redirects must stay unfollowed"
        if request.url.path not in {"/rss", "/overlap"}:
            return httpx.Response(302, headers={"Location": "https://elsewhere.example/story"})
        return httpx.Response(200, text=f'<rss version="2.0"><channel>{items}</channel></rss>')

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), follow_redirects=True
    ) as client:
        provider = OpenAIProvider(client, api_key="unused-fixture", model="fixture")
        brief = await build_brief(
            [source, overlapping_feed], date(2026, 11, 18), client, provider=provider
        )
        sparse = await build_brief([source], date(2026, 11, 1), client)

    assert re.findall(r"^## (.*)$", brief, re.MULTILINE) == [
        "Executive Summary",
        "Macro",
        "US Equities",
        "India",
        "AI",
        "Private Credit",
        "Private Equity",
        "M&A",
        "Outlier Events",
        "Watchlist",
    ]
    assert len(re.findall(r"^### ", brief, re.MULTILINE)) == len(headlines)
    for headline in headlines:
        assert brief.count(f"### {headline}\n") == 1
    source_links = re.findall(r"^- \[[^\n]+?\]\(https://example\.com/story/(\d+)\)", brief, re.M)
    assert sorted(map(int, source_links)) == list(range(len(headlines)))
    assert "Private-credit stress.** Private credit lender reports loan defaults" in brief
    assert "No outliers could be established" in brief
    assert brief.count(" · headline") == len(headlines)
    assert "Requested date precedes the dated entries" in sparse
    assert "No eligible stories" in sparse


@pytest.mark.asyncio
async def test_ollama_requests_local_structured_output(monkeypatch) -> None:
    monkeypatch.delenv("SENTINEL_OLLAMA_URL", raising=False)

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://127.0.0.1:11434/api/chat"
        assert "Authorization" not in request.headers
        payload = json.loads(request.content)
        assert payload["model"] == "qwen3:4b"
        assert "source_article_ids" in payload["format"]["required"]
        assert payload["think"] is False
        return httpx.Response(200, json={"done": True, "message": {"content": "{}"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = OllamaProvider(client, model="qwen3:4b")
        assert await provider.complete("fixture") == "{}"
