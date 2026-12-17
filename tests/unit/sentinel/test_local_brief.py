"""Exercise the daily brief from feed download through source-linked rendering."""

from datetime import date
import json
import re

import httpx
import pytest

from sentinel.config.loaders import load_sources
from sentinel.intelligence.openai_provider import OpenAIProvider
from sentinel.services.brief import build_brief
from sentinel_core.exceptions.base import IntelligenceError


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_output", [True, False])
async def test_brief_filters_utc_date_and_preserves_provider_evidence(valid_output: bool) -> None:
    source = load_sources("configs/brief-demo.yaml")[0]
    broken = source.model_copy(update={"name": "Broken feed", "url": "https://example.org/rss"})

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "example.org":
            return httpx.Response(503)
        if request.url.host == "api.openai.com":
            assert request.headers["Authorization"] == "Bearer test-key"
            prompt = json.loads(request.content)["messages"][0]["content"]
            assert "A late release" not in prompt
            assert "2026-11-18T23:55:00+00:00" in prompt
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
            }
            if not valid_output:
                event["asset_class"] = "unknown_class"
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": json.dumps(event)}}
                    ]
                },
            )
        assert "Authorization" not in request.headers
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
        if not valid_output:
            with pytest.raises(IntelligenceError, match="did not match the event schema"):
                await build_brief([source], date(2026, 11, 18), client, provider=provider)
            return
        brief = await build_brief([source, broken], date(2026, 11, 18), client, provider=provider)
    assert "### Provider synthesis" in brief
    assert "[Federal Reserve publishes minutes](https://example.com/minutes)" in brief
    assert "Coverage incomplete. Feed errors: Broken feed." in brief
    assert "https://example.com/late" not in brief
