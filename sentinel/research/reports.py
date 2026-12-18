"""Generate source-linked research from the stored market-event corpus."""

from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
import re
from urllib.parse import quote

from selectolax.parser import HTMLParser

from sentinel.knowledge.search import EventHit, KnowledgeSearch
from sentinel_core.enums import Sector
from sentinel_core.models import Article, Company, Theme


class ResearchKind(StrEnum):
    """Research formats sharing a common evidence template."""

    DOSSIER = "company dossier"
    THEME = "theme report"
    SECTOR = "sector analysis"
    WEEKLY = "weekly outlook"
    MONTHLY = "monthly outlook"


_QUESTIONS = {
    ResearchKind.DOSSIER: (
        "Check whether upcoming filings or guidance confirm the changes described in the sources.",
        "Identify which reported developments could affect revenue, costs, or financing. "
        "Verify the size and timing before modeling them.",
    ),
    ResearchKind.THEME: (
        "Look for corroboration across independent companies and regions.",
        "Check for counterexamples and whether reported milestones translated into adoption.",
    ),
    ResearchKind.SECTOR: (
        "Compare company disclosures for shared demand, margin, or financing pressures.",
        "Check whether the evidence reflects a sector trend or a few issuers.",
    ),
    ResearchKind.WEEKLY: (
        "Check which developments receive confirmation or a reversal in the coming week.",
        "Verify upcoming release dates and previously announced milestones with primary sources.",
    ),
    ResearchKind.MONTHLY: (
        "Compare developments with the prior month before inferring a persistent trend.",
        "Check forward guidance and release calendars for the next month.",
    ),
}


def _window(kind: ResearchKind, as_of: date, days: int) -> tuple[date, date]:
    if kind == ResearchKind.WEEKLY:
        end = as_of - timedelta(days=as_of.weekday())
        return end - timedelta(days=7), end
    if kind == ResearchKind.MONTHLY:
        end = as_of.replace(day=1)
        return (end - timedelta(days=1)).replace(day=1), end
    if not 1 <= days <= 366:
        raise ValueError("Lookback must be between 1 and 366 days.")
    end = as_of + timedelta(days=1)
    return end - timedelta(days=days), end


def _markdown(text: str) -> str:
    return re.sub(r"([\\`*_{}\[\]<>!|~])", r"\\\1", " ".join(text.split()))


def _excerpt(article: Article) -> str:
    text = article.summary or article.content
    if not text:
        return ""
    parsed = HTMLParser(text[:4000])
    parsed.strip_tags(["script", "style"])
    plain = " ".join(parsed.text(separator=" ", strip=True).split())
    return _markdown(plain if len(plain) <= 280 else plain[:280].rstrip() + "…")


def _distribution(values: Sequence[str]) -> str:
    counts = Counter(
        "US" if label.lower() == "us" else label.replace("_", " ").title() for label in values
    )
    return ", ".join(f"{name} ({count})" for name, count in counts.most_common())


def _analysis(kind: ResearchKind, hits: Sequence[EventHit], prior_count: int | None) -> str:
    if kind == ResearchKind.DOSSIER:
        corroborated = sum(len({article.source_id for article in hit.articles}) > 1 for hit in hits)
        return (
            f"{corroborated} of {len(hits)} developments have coverage from multiple "
            "configured sources. Check single-source developments against issuer disclosures."
        )
    if kind == ResearchKind.THEME:
        regions = _distribution([hit.event.region.value for hit in hits])
        return f"Theme coverage by event region · {regions}. Check how widely the theme applies."
    if kind == ResearchKind.SECTOR:
        asset_classes = _distribution([hit.event.asset_class.value for hit in hits])
        return f"Sector coverage by asset class · {asset_classes}. Compare implications by market."
    regions = _distribution([hit.event.region.value for hit in hits])
    return (
        f"Reviewed {len(hits)} selected events in this period and "
        f"{prior_count} in the prior period, using the same report limit. "
        f"Current coverage by region · {regions}."
    )


def _render(
    title: str,
    kind: ResearchKind,
    start: date,
    end: date,
    hits: Sequence[EventHit],
    limit: int,
    prior_count: int | None,
) -> str:
    lines = [
        f"# {_markdown(title)}",
        "",
        f"**Event window (UTC)** · {start} through {end - timedelta(days=1)}",
        "",
        "## Coverage",
        "",
    ]
    if not hits:
        lines.append("No sourced market events match the selected subject and period.")
    else:
        sources = {str(article.url) for hit in hits for article in hit.articles}
        sectors = _distribution(
            [hit.event.sector.value if hit.event.sector else "Unclassified" for hit in hits]
        )
        lines.extend(
            [
                f"Reviewed {len(hits)} stored events and {len(sources)} distinct article links "
                f"(up to {limit} recent events).",
                f"Sector coverage in this selection · {sectors}.",
                _analysis(kind, hits, prior_count),
                "",
                "## Reported developments",
            ]
        )
        for hit in hits:
            lines.extend(
                ["", f"### {hit.event.occurred_at.date()} · {_markdown(hit.event.title)}", ""]
            )
            if not hit.event.summary.startswith("Source headlines:"):
                lines.extend([f"**Stored event assessment** · {_markdown(hit.event.summary)}", ""])
            for article in hit.articles:
                url = quote(str(article.url), safe=":/?&=%#@!$'*+,;[]")
                excerpt = _excerpt(article)
                day = (article.published_at or article.fetched_at).date()
                source = f"- [{_markdown(article.title)}]({url}) · {day}"
                if excerpt and excerpt.casefold() != _markdown(article.title).casefold():
                    source += f" · {excerpt}"
                lines.append(source)

    lines.extend(
        [
            "",
            "## What to verify next",
            "",
            *(f"- {question}" for question in _QUESTIONS[kind]),
            "",
            "## Evidence limits",
            "",
            "Coverage reflects articles stored in Sentinel. Source text may be excerpted. "
            "Articles from before the event window can provide context. Article dates use "
            "publication time when available and retrieval time otherwise. "
            "The database can include articles added after the dates they cover.",
            "",
        ]
    )
    return "\n".join(lines)


def build_report(
    knowledge: KnowledgeSearch,
    kind: ResearchKind,
    *,
    as_of: date,
    identifier: str | None = None,
    days: int = 90,
    limit: int = 20,
) -> str:
    """Render a company, theme, sector, weekly, or monthly research brief."""
    try:
        start, end = _window(kind, as_of, days)
        prior_window = (
            _window(kind, start, days)
            if kind in (ResearchKind.WEEKLY, ResearchKind.MONTHLY)
            else None
        )
    except OverflowError as exc:
        raise ValueError("The as-of date is too close to the supported calendar bounds.") from exc
    subject: Company | Theme | Sector | None = None
    title = kind.value.title()
    if kind in (ResearchKind.DOSSIER, ResearchKind.THEME, ResearchKind.SECTOR):
        if not identifier or not identifier.strip():
            raise ValueError(f"An identifier is required for the {kind.value}.")
        if kind == ResearchKind.SECTOR:
            subject = Sector(identifier.strip().lower().replace(" ", "_"))
            title += f" · {subject.value.replace('_', ' ').title()}"
        else:
            subject = knowledge.research_subject(
                "company" if kind == ResearchKind.DOSSIER else "theme", identifier
            )
            title += f" · {subject.name}"
            if isinstance(subject, Company) and subject.ticker:
                title += f" ({subject.ticker})"
    hits = knowledge.research_events(
        start=datetime.combine(start, time.min, UTC),
        end=datetime.combine(end, time.min, UTC),
        subject=subject,
        limit=limit,
    )
    prior_count = None
    if prior_window is not None:
        prior_start, prior_end = prior_window
        prior_count = len(
            knowledge.research_events(
                start=datetime.combine(prior_start, time.min, UTC),
                end=datetime.combine(prior_end, time.min, UTC),
                limit=limit,
            )
        )
    return _render(title, kind, start, end, hits, limit, prior_count)
