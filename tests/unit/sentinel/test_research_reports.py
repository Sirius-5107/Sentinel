"""Exercise research commands against stored event and article evidence."""

from datetime import UTC, datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from tests.unit.sentinel.test_knowledge_ingestion import _persisted_event
from typer.testing import CliRunner

from sentinel.cli import app
from sentinel.db.models import ArticleORM, Base, MarketEventORM
from sentinel.db.repository import CompanyRepository, KnowledgeRepository, ThemeRepository
from sentinel_core.models import Company, Theme


def test_research_cli_renders_scoped_evidence_and_closed_periods(tmp_path, monkeypatch) -> None:
    url = f"sqlite:///{(tmp_path / 'research.db').as_posix()}"
    monkeypatch.setenv("SENTINEL_DB_URL", url)
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    company = CompanyRepository(sessions).save_company(
        Company(name="Example Bank", ticker="NYSE:TEST")
    )
    theme = ThemeRepository(sessions).save_theme(
        Theme(name="Interest Rates", slug="interest-rates")
    )
    repository = KnowledgeRepository(sessions)
    eligible_url = ""
    for title, event_day, source_day, linked in (
        ("Eligible development", 18, 18, True),
        ("Other subject", 19, 19, False),
        ("Article beyond the cutoff", 20, 23, True),
        ("Event at the cutoff", 23, 23, True),
    ):
        event, article = _persisted_event(sessions)
        with sessions.begin() as session:
            event_row = session.get_one(MarketEventORM, str(event.id))
            event_row.occurred_at = datetime(2026, 11, event_day, tzinfo=UTC)
            event_row.title = title
            article_row = session.get_one(ArticleORM, str(article.id))
            article_row.fetched_at = datetime(2026, 11, source_day, tzinfo=UTC)
            article_row.summary = "<p>Reported policy update.</p><script>hidden()</script>"
        if linked:
            repository.save_market_event_knowledge(
                market_event_id=event.id, company_ids=[company.id], theme_ids=[theme.id]
            )
        if title == "Eligible development":
            eligible_url = str(article.url)
    engine.dispose()
    assert eligible_url

    runner = CliRunner()
    commands = [
        (["dossier", "NYSE:TEST"], "Company Dossier", False),
        (["theme", "Interest Rates"], "Theme Report", False),
        (["sector", "financials"], "Sector Analysis", True),
        (["outlook", "weekly"], "Weekly Outlook", True),
    ]
    analysis = {
        "Company Dossier": "have coverage from multiple configured sources",
        "Theme Report": "Theme coverage by event region",
        "Sector Analysis": "Sector coverage by asset class",
        "Weekly Outlook": "2 selected events in this period and 0 in the prior period",
    }
    for args, title, sees_other in commands:
        as_of = "2026-11-23" if title == "Weekly Outlook" else "2026-11-22"
        result = runner.invoke(app, ["research", *args, "--as-of", as_of, "--limit", "2"])
        assert result.exit_code == 0, result.output
        assert f"# {title}" in result.output
        assert "Eligible development" in result.output
        assert eligible_url in result.output
        assert "Reported policy update." in result.output
        assert "Stored event assessment" in result.output
        assert analysis[title] in result.output
        assert "hidden()" not in result.output
        assert ("Other subject" in result.output) == sees_other
        assert "Article beyond the cutoff" not in result.output
        assert "Event at the cutoff" not in result.output
    output = tmp_path / "outlook.md"
    result = runner.invoke(
        app, ["research", "outlook", "monthly", "--as-of", "2026-12-01", "--output", str(output)]
    )
    assert result.exit_code == 0, result.output
    monthly = output.read_text(encoding="utf-8")
    assert "2026-11-01 through 2026-11-30" in monthly
    assert "Event at the cutoff" in monthly
    empty = runner.invoke(app, ["research", "sector", "energy", "--as-of", "2026-11-22"])
    assert empty.exit_code == 0
    assert "No sourced market events" in empty.output
    missing = runner.invoke(app, ["research", "dossier", "UNLISTED"])
    assert missing.exit_code == 1
    assert "No company matched" in missing.output
