"""Exercise a knowledge replay from RSS through event provenance and entity links."""

from datetime import date

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from sentinel.config.loaders import load_sources
from sentinel.db.models import ArticleORM, Base, DailyReportORM, MarketEventORM
from sentinel.db.repository import ThemeRepository
from sentinel.services.knowledge_collection import ingest_knowledge_day
from sentinel_core.models import Theme


@pytest.mark.asyncio
async def test_knowledge_collection_replays_the_same_event_without_a_report() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False, autoflush=False)
    theme = ThemeRepository(sessions).save_theme(Theme(name="Chip Demand", slug="chip-demand"))
    feed = httpx.MockTransport(
        lambda _: httpx.Response(
            200,
            text="""<rss version="2.0"><channel><title>Fixture</title><item>
            <title>NVIDIA (NASDAQ:NVDA) raises its outlook on chip demand</title>
            <link>https://example.com/nvidia-guidance</link>
            <pubDate>Wed, 18 Nov 2026 21:00:00 GMT</pubDate>
            </item></channel></rss>""",
        )
    )
    async with httpx.AsyncClient(transport=feed) as client:
        for _ in range(2):
            # Reload each time to mirror a new CLI invocation with fresh in-memory source IDs.
            sources = load_sources("configs/brief-demo.yaml")
            assert await ingest_knowledge_day(sources, date(2026, 11, 18), client, sessions) == (
                1,
                [],
            )
    with sessions() as session:
        event = session.scalars(select(MarketEventORM)).one()
        article = session.scalars(select(ArticleORM)).one()
        assert [support.id for support in event.articles] == [article.id]
        assert [company.ticker for company in event.companies] == ["NASDAQ:NVDA"]
        assert [entry.id for entry in event.themes] == [str(theme.id)]
        assert session.scalars(select(DailyReportORM)).first() is None
    engine.dispose()
