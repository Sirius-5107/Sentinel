"""Render a daily brief from sourced events and optional model analysis."""

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from html import unescape
import re
from textwrap import shorten
from urllib.parse import quote, urlencode
from uuid import UUID

from sentinel.intelligence.prompts.event_synthesis import prompt_evidence
from sentinel.intelligence.synthesiser import EventAnalysis
from sentinel.research.cross_asset import Family, Reaction
from sentinel_core.enums import AssetClass, EventSeverity, MarketRegion, Sector
from sentinel_core.models import Article, MarketEvent

_SECTIONS = ("Macro", "US Equities", "India", "AI", "Private Credit", "Private Equity", "M&A")
_NON_COMPANIES = {
    "european central bank",
    "ecb",
    "federal reserve",
    "fed",
    "bank of england",
    "bank of japan",
    "reserve bank of india",
    "rbi",
    "us futures",
}
_TOPICS = (
    ("M&A", r"\b(?:m\s*&\s*a|mergers?|acquires?|acquisitions?|takeovers?|buyouts?)\b"),
    (
        "AI",
        r"\b(?:artificial intelligence|ai|llms?|data cent(?:er|re)s?|gpus?|"
        r"openai|anthropic|nvidia chips?)\b",
    ),
    ("Private Credit", r"\b(?:private (?:credit|debt)|direct lending|direct lender)\b"),
    ("Private Equity", r"\b(?:private equity|venture capital|growth equity)\b"),
)
_WATCHLIST = (
    (
        "US rates",
        r"\b(?:federal reserve|fomc|treasury yields?|fed funds)\b",
        "Check the next Fed communication or US inflation release for changes to the rate outlook.",
    ),
    (
        "India equities",
        r"\b(?:sensex|nifty(?: 50)?|bse|nse|indian equities)\b",
        "Check the next local market session and affected companies' filings for follow-through.",
    ),
    (
        "AI infrastructure",
        r"\b(?:ai infrastructure|data cent(?:er|re)s?|gpus?|ai chips?|nvidia chips?)\b",
        "Check supplier announcements and customer filings for confirmed capacity and spending.",
    ),
    (
        "Private-credit stress",
        r"\b(?:defaults?|nonaccruals?|non-accruals?|restructur\w+|impair\w+|distress\w+)\b",
        "Check lender reports for changes in defaults, non-accruals, or recoveries.",
    ),
)


def _markdown(text: str) -> str:
    return re.sub(r"([\\`*_{}\[\]<>!|~])", r"\\\1", " ".join(unescape(text).split()))


def _section(event: MarketEvent, evidence: Sequence[Article]) -> str | None:
    headlines = unescape(" ".join(article.title for article in evidence))
    for section, pattern in _TOPICS:
        if re.search(pattern, headlines, re.I):
            return section
    if event.asset_class == AssetClass.PRIVATE_CREDIT:
        return "Private Credit"
    if event.asset_class == AssetClass.PRIVATE_EQUITY:
        return "Private Equity"
    if re.search(r"\b(?:nasdaq|nyse|wall street|us stocks|s&p 500)\b", headlines, re.I):
        return "US Equities"
    if event.region == MarketRegion.INDIA:
        return "India"
    if event.asset_class == AssetClass.EQUITY and event.region == MarketRegion.US:
        return "US Equities"
    if event.asset_class in (AssetClass.MACRO, AssetClass.FIXED_INCOME, AssetClass.CURRENCIES):
        return "Macro"
    if evidence[0].region == MarketRegion.INDIA:
        return "India"
    if evidence[0].asset_class == AssetClass.EQUITY and evidence[0].region == MarketRegion.US:
        return "US Equities"
    if evidence[0].asset_class in (
        AssetClass.MACRO,
        AssetClass.FIXED_INCOME,
        AssetClass.CURRENCIES,
    ):
        return "Macro"
    return None


def _link(article: Article) -> str:
    url = quote(str(article.url), safe=":/?&=%#@!$'*+,;[]")
    return f"[{_markdown(article.title)}]({url})"


def _evidence_text(articles: Sequence[Article]) -> str:
    return " ".join(
        " ".join(filter(None, (article.title, article.summary, article.content)))
        for article in articles
    )


def _excerpt(articles: Sequence[Article], levels: Mapping[UUID, str]) -> str:
    return next(
        (
            article.summary or article.content or ""
            for article in articles
            if levels[article.id] != "headline"
        ),
        "",
    )


def render_brief(
    coverage_date: date,
    events: Sequence[MarketEvent],
    articles: Mapping[UUID, Article],
    levels: Mapping[UUID, str],
    provenance: Mapping[UUID, Sequence[UUID]],
    analysis: Mapping[UUID, EventAnalysis],
    *,
    failed_feeds: Sequence[str],
    outside_retention: Sequence[str],
    working_feeds: int,
    model_failed: bool,
    market_reactions: Sequence[tuple[str, Family, Reaction]] = (),
    generated_at: datetime | None = None,
) -> str:
    """Render the same Markdown for local review and scheduled delivery."""
    evidence = {event.id: [articles[item] for item in provenance[event.id]] for event in events}

    def importance(event: MarketEvent) -> float:
        if event.id in analysis:
            return event.importance_score
        return max(article.importance_score or 0 for article in evidence[event.id])

    ranked = sorted(
        events,
        key=lambda event: (
            event.id not in analysis,
            -importance(event),
            event.occurred_at,
            event.title,
        ),
    )
    sections: dict[str, list[MarketEvent]] = {name: [] for name in _SECTIONS}
    included: list[tuple[MarketEvent, str]] = []
    routed: list[tuple[MarketEvent, str]] = []
    for event in ranked:
        name = _section(event, evidence[event.id])
        if name is None:
            continue
        routed.append((event, name))
        if len(sections[name]) < 3:
            sections[name].append(event)
            included.append((event, name))

    lines = [f"# Sentinel Daily Brief — {coverage_date} UTC", ""]
    if generated_at is not None and coverage_date == generated_at.astimezone(UTC).date():
        lines.extend([f"**Coverage through generation time.** {generated_at:%H:%M} UTC.", ""])
    has_measured_moves = any(
        move.change is not None and move.endpoint == coverage_date
        for _, _, row in market_reactions
        for move in row.measures
    )
    if model_failed:
        lines.extend(
            ["**Evidence-only brief.** Model analysis was unavailable or failed validation.", ""]
        )
    elif not any(event.id in analysis for event, _ in included):
        status = (
            "Measured market moves are included below."
            if has_measured_moves
            else "Market implications have not been assessed."
        )
        lines.extend([f"**Evidence-only brief.** {status}", ""])
    else:
        lines.extend(["**Model-assisted brief.** Interpretations are labeled below.", ""])
    lines.extend(
        [
            f"{working_feeds} feeds read · {len(articles)} usable articles"
            f" · {len(included)} stories selected",
            "",
        ]
    )
    if failed_feeds:
        lines.extend(
            [f"Coverage incomplete. Feed errors: {_markdown(', '.join(failed_feeds))}.", ""]
        )
    if outside_retention:
        lines.extend(
            [
                "Requested date precedes the dated entries available from "
                f"{_markdown(', '.join(outside_retention))}.",
                "",
            ]
        )

    lines.extend(["## Executive Summary", ""])
    for event, name in included[:3]:
        sources = evidence[event.id]
        editorial = analysis.get(event.id)
        detail = editorial.market_relevance if editorial else _excerpt(sources, levels)
        links = " · ".join(_link(article) for article in sources[:2])
        line = f"- **{_markdown(event.title)}** ({name})."
        if detail:
            label = "Interpretation" if editorial else "Source reports"
            line += f" {label}: {_markdown(shorten(detail, width=220))}"
        lines.append(f"{line} {links}")
    if not included:
        lines.append("No eligible stories were identified in the available coverage.")
    lines.append("")

    if market_reactions:
        lines.extend(["## Observed market reaction", ""])
        lines.extend(
            [
                "Treasury changes from the prior observation to the release-day observation. "
                "Figures come from the local historical data snapshot.",
                "",
            ]
        )
        for snapshot_id, family, row in market_reactions:
            changes = ", ".join(
                f"{move.title} {move.change:+.1f} bp"
                for move in row.measures
                if move.change is not None and move.endpoint == coverage_date
            )
            source = quote(row.event.source_url, safe=":/?&=%#@!$'*+,;[]")
            query = urlencode(
                {
                    "view": "rates",
                    "family": family,
                    "event": row.event.released_at.isoformat(),
                    "snapshot_id": snapshot_id,
                }
            )
            summary = (
                f"{changes}." if changes else "Same-day Treasury observations are unavailable."
            )
            lines.append(
                f"- **{_markdown(row.event.title)}.** {summary} "
                f"[Original release]({source}) · [Open study](./dashboard/research?{query})"
            )
        lines.append("")

    for name, stories in sections.items():
        lines.extend([f"## {name}", ""])
        if not stories:
            lines.extend(["Insufficient evidence in the available coverage.", ""])
        for event in stories:
            sources = evidence[event.id]
            editorial = analysis.get(event.id)
            lines.extend([f"### {_markdown(event.title)}", ""])
            if editorial is None:
                excerpt = _excerpt(sources, levels)
                if excerpt:
                    lines.extend([f"Source reports: {_markdown(shorten(excerpt, width=320))}", ""])
                lines.extend(["Market implications have not been assessed.", ""])
            else:
                lines.extend([f"**What happened.** {_markdown(event.summary)}", ""])
                if editorial.market_relevance:
                    lines.extend(
                        [
                            "**Why it matters (interpretation).** "
                            + _markdown(editorial.market_relevance),
                            "",
                        ]
                    )
                if editorial.uncertainty:
                    lines.extend([f"**Uncertainty.** {_markdown(editorial.uncertainty)}", ""])
                cited_text = " ".join(prompt_evidence(article) for article in sources)
                companies = list(
                    dict.fromkeys(
                        name.strip()
                        for name in editorial.affected_companies
                        if name.strip()
                        and name.strip().casefold() not in _NON_COMPANIES
                        and re.search(rf"(?<!\w){re.escape(name.strip())}(?!\w)", cited_text, re.I)
                    )
                )
                affected = _markdown(", ".join(companies))
                if event.sector not in (Sector.UNKNOWN, None):
                    sector = event.sector.value.replace("_", " ").title()
                    affected = ", ".join(filter(None, (affected, sector)))
                if affected:
                    lines.extend([f"**Affected companies or sectors.** {affected}", ""])
            lines.extend(f"- {_link(article)} · {levels[article.id]}" for article in sources)
            lines.append("")

    lines.extend(["## Outlier Events", ""])
    outliers = [
        (event, name)
        for event, name in included
        if event.severity in (EventSeverity.HIGH, EventSeverity.CRITICAL)
        and event.id in analysis
        and analysis[event.id].outlier_reason
    ]
    if not outliers:
        lines.append("No outliers could be established from the available evidence.")
    for event, name in outliers[:3]:
        reason = analysis[event.id].outlier_reason or ""
        lines.append(
            f"- **{_markdown(event.title)}** ({name}). {_markdown(reason)} "
            f"{_link(evidence[event.id][0])}"
        )
    lines.extend(["", "## Watchlist", ""])
    for label, pattern, follow_up in _WATCHLIST:
        for event, name in routed:
            if label == "Private-credit stress" and name != "Private Credit":
                continue
            source = next(
                (
                    article
                    for article in evidence[event.id]
                    if re.search(pattern, _evidence_text([article]), re.I)
                ),
                None,
            )
            if source:
                lines.append(
                    f"- **{label}.** {_markdown(source.title)} ({name}). "
                    f"{follow_up} {_link(source)}"
                )
                break
        else:
            lines.append(f"- **{label}.** Insufficient evidence for an update.")
    return "\n".join([*lines, ""])
