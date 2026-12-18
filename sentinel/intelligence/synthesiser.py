"""Event synthesis for the Phase 4 intelligence layer."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import re
import uuid

from pydantic import BaseModel, Field, field_validator

from sentinel.intelligence.prompts.event_synthesis import event_synthesis_prompt, prompt_evidence
from sentinel_core.enums import AssetClass, EventSeverity, MarketRegion, Sector, Sentiment
from sentinel_core.exceptions.base import IntelligenceError
from sentinel_core.interfaces.protocols import LLMProviderProtocol
from sentinel_core.models import Article, MarketEvent
from sentinel_core.types import ConfidenceScore, ImportanceScore

_TITLE_STOP_WORDS = frozenset(
    {
        "and",
        "after",
        "amid",
        "are",
        "for",
        "from",
        "has",
        "have",
        "into",
        "its",
        "new",
        "that",
        "the",
        "their",
        "this",
        "with",
        "will",
        "says",
        "said",
    }
)
_EVENT_WINDOW = timedelta(hours=48)


class EventAnalysis(BaseModel):
    """Editorial interpretation stored only in the generated daily brief."""

    market_relevance: str | None = Field(max_length=500)
    affected_companies: list[str] = Field(max_length=8)
    uncertainty: str | None = Field(max_length=350)
    outlier_reason: str | None = Field(max_length=350)


class MarketEventCandidate(BaseModel):
    """Application-layer candidate schema for LLM-generated event synthesis."""

    title: str = Field(min_length=1, max_length=300)
    summary: str = Field(min_length=100, max_length=2000)
    asset_class: AssetClass
    region: MarketRegion
    sector: Sector | None = None
    severity: EventSeverity
    sentiment: Sentiment
    sentiment_confidence: ConfidenceScore
    importance_score: ImportanceScore
    importance_confidence: ConfidenceScore
    occurred_at: datetime
    source_article_ids: list[uuid.UUID] = Field(min_length=1)
    analysis: EventAnalysis | None = None

    @field_validator("occurred_at")
    @classmethod
    def _normalise_occurred_at(cls, value: datetime) -> datetime:
        """Normalise candidate timestamps to UTC and reject naive values."""
        if value.tzinfo is None:
            raise ValueError("occurred_at must be timezone-aware.")
        return value.astimezone(UTC)

    @field_validator("source_article_ids")
    @classmethod
    def _validate_provenance(cls, value: list[uuid.UUID]) -> list[uuid.UUID]:
        """Require a candidate to have at least one article support record."""
        if not value:
            raise ValueError("MarketEvent candidates require at least one source Article.")
        return value


@dataclass(frozen=True)
class SynthesisedMarketEvent:
    """A validated market event plus the provenance metadata used by the app layer."""

    market_event: MarketEvent
    source_article_ids: tuple[uuid.UUID, ...]
    analysis: EventAnalysis | None = None


class EventSynthesiser:
    """Group processed articles into validated market events."""

    def __init__(self, provider: LLMProviderProtocol | None = None) -> None:
        """Create a synthesiser with an optional LLM provider boundary."""
        self.provider = provider
        self._provenance: dict[uuid.UUID, tuple[uuid.UUID, ...]] = {}
        self.analysis: dict[uuid.UUID, EventAnalysis] = {}

    @property
    def provenance(self) -> dict[uuid.UUID, tuple[uuid.UUID, ...]]:
        """Return the most recent event provenance map."""
        return dict(self._provenance)

    async def synthesise(
        self,
        articles: Sequence[Article],
        *,
        provider: LLMProviderProtocol | None = None,
        require_provider_output: bool = False,
        evidence_levels: Mapping[uuid.UUID, str] | None = None,
        model_group_limit: int = 24,
    ) -> list[MarketEvent]:
        """Create a validated MarketEvent for each deterministic evidence group."""
        self._provenance.clear()
        self.analysis.clear()
        if not articles:
            return []
        grouped = self._group_articles(articles)
        model_groups: set[uuid.UUID] = set()
        if evidence_levels is not None and (provider or self.provider) is not None:
            grouped.sort(
                key=lambda group: (
                    -max(article.importance_score or 0 for article in group),
                    group[0].published_at or group[0].fetched_at,
                    group[0].title,
                )
            )
            substantive_groups = [
                group
                for group in grouped
                if any(evidence_levels[article.id] != "headline" for article in group)
            ]
            model_groups = {group[0].id for group in substantive_groups[:model_group_limit]}
        events: list[MarketEvent] = []
        use_editorial_model = (
            evidence_levels is not None and (provider or self.provider) is not None
        )
        batch_size = 4 if use_editorial_model else 1
        for start in range(0, len(grouped), batch_size):
            jobs = [
                self._synthesise_group(
                    group,
                    provider=provider,
                    require_provider_output=require_provider_output,
                    evidence_levels=evidence_levels,
                    skip_model=use_editorial_model and group[0].id not in model_groups,
                )
                for group in grouped[start : start + batch_size]
            ]
            for result in await asyncio.gather(*jobs, return_exceptions=True):
                if isinstance(result, BaseException):
                    raise result
                events.append(result.market_event)
                self._provenance[result.market_event.id] = result.source_article_ids
                if result.analysis is not None:
                    self.analysis[result.market_event.id] = result.analysis
        return events

    def _group_articles(self, articles: Sequence[Article]) -> list[list[Article]]:
        """Group close, similar headlines without chaining unrelated articles."""
        groups: list[list[Article]] = []
        for article in sorted(
            articles,
            key=lambda item: (item.published_at or item.fetched_at, item.id),
        ):
            for group in groups:
                if all(self._same_event(article, previous) for previous in group):
                    group.append(article)
                    break
            else:
                groups.append([article])
        return groups

    @staticmethod
    def _same_event(left: Article, right: Article) -> bool:
        """Use conservative headline overlap within a bounded reporting window."""
        left_time = left.published_at or left.fetched_at
        right_time = right.published_at or right.fetched_at
        if abs(left_time - right_time) > _EVENT_WINDOW:
            return False
        titles = [left.title.casefold(), right.title.casefold()]
        same_bank = all(re.search(r"\b(?:ecb|european central bank)\b", title) for title in titles)
        same_action = all(re.search(r"\b(?:raises?|hikes?)\b", title) for title in titles)
        rates = [set(re.findall(r"\b\d+(?:\.\d+)?\s*%", title)) for title in titles]
        if same_bank and same_action and rates[0] & rates[1]:
            return left_time.date() == right_time.date()
        if (left.asset_class, left.region, left.sector) != (
            right.asset_class,
            right.region,
            right.sector,
        ):
            return False
        left_words = set(re.findall(r"[a-z0-9]+", left.title.casefold())) - _TITLE_STOP_WORDS
        right_words = set(re.findall(r"[a-z0-9]+", right.title.casefold())) - _TITLE_STOP_WORDS
        shared = len(left_words & right_words)
        # shortcut: lexical overlap can miss paraphrases or conflate similar headlines;
        # replace after evaluation against a labeled event dataset.
        return shared >= 2 and shared / len(left_words | right_words) >= 0.5

    async def _synthesise_group(
        self,
        group: Sequence[Article],
        *,
        provider: LLMProviderProtocol | None = None,
        require_provider_output: bool = False,
        evidence_levels: Mapping[uuid.UUID, str] | None = None,
        skip_model: bool = False,
    ) -> SynthesisedMarketEvent:
        """Validate one group into a single MarketEvent."""
        source_ids = tuple(article.id for article in group)
        if not source_ids:
            raise IntelligenceError(
                "Cannot construct a MarketEvent without source Article provenance."
            )

        effective_provider = provider or self.provider
        headline_only = evidence_levels is not None and all(
            evidence_levels[article.id] == "headline" for article in group
        )
        candidate = None
        if effective_provider is not None and not headline_only and not skip_model:
            try:
                raw = await effective_provider.complete(
                    event_synthesis_prompt(group, evidence_levels=evidence_levels),
                    max_tokens=900 if evidence_levels is not None else 400,
                    temperature=0.0,
                )
            except IntelligenceError:
                raise
            except Exception as exc:  # pragma: no cover - provider failures are surfaced by tests
                raise IntelligenceError(
                    "LLM event synthesis failed for the supplied articles."
                ) from exc
            candidate = self._parse_candidate(raw)

        if candidate is None:
            if require_provider_output and not headline_only and not skip_model:
                raise IntelligenceError("Model output did not match the event schema.")
            valid = self._fallback_candidate(group)
        else:
            valid = self._validate_candidate(candidate, group)
            if evidence_levels is not None and valid.analysis is None:
                raise IntelligenceError("Model output omitted the daily brief analysis.")
            if evidence_levels is not None and all(
                evidence_levels[item] == "headline" for item in valid.source_article_ids
            ):
                raise IntelligenceError("Model analysis cited only headlines.")
            if evidence_levels is not None and valid.occurred_at.date() not in {
                (article.published_at or article.fetched_at).date()
                for article in group
                if article.id in valid.source_article_ids
            }:
                raise IntelligenceError("Model event date is outside its cited coverage.")
            if evidence_levels is not None and valid.analysis is not None:
                evidence = " ".join(
                    prompt_evidence(article)
                    for article in group
                    if article.id in valid.source_article_ids
                )
                valid.analysis.affected_companies = [
                    name
                    for name in valid.analysis.affected_companies
                    if name.strip()
                    and re.search(rf"(?<!\w){re.escape(name.strip())}(?!\w)", evidence, re.I)
                ]
        event = MarketEvent(
            title=valid.title,
            summary=valid.summary,
            asset_class=valid.asset_class,
            region=valid.region,
            sector=valid.sector,
            severity=valid.severity,
            sentiment=valid.sentiment,
            sentiment_confidence=valid.sentiment_confidence,
            importance_score=valid.importance_score,
            importance_confidence=valid.importance_confidence,
            occurred_at=valid.occurred_at,
        )
        return SynthesisedMarketEvent(
            market_event=event,
            source_article_ids=tuple(dict.fromkeys(valid.source_article_ids)),
            analysis=valid.analysis,
        )

    @staticmethod
    def _fallback_candidate(group: Sequence[Article]) -> MarketEventCandidate:
        """Create a deterministic fallback event from the evidence."""
        first = group[0]
        asset_class = first.asset_class or AssetClass.OTHER
        region = first.region or MarketRegion.GLOBAL
        sector = first.sector or Sector.UNKNOWN
        summary = "Source headlines: " + "; ".join(article.title for article in group)
        summary = summary[:1800] + ". Market implications have not been assessed."
        if len(summary) < 100:
            summary += " This event requires further analysis and review of its supporting sources."
        return MarketEventCandidate(
            title=first.title,
            summary=summary,
            asset_class=asset_class,
            region=region,
            sector=sector,
            severity=EventSeverity.MEDIUM,
            sentiment=Sentiment.NEUTRAL,
            sentiment_confidence=0.5,
            importance_score=4.0,
            importance_confidence=0.5,
            occurred_at=(first.published_at or first.fetched_at).astimezone(UTC),
            source_article_ids=[item.id for item in group],
        )

    @staticmethod
    def _parse_candidate(raw: str) -> MarketEventCandidate | None:
        """Parse an LLM-produced JSON response into a validated candidate schema."""
        payload = raw.strip()
        if not payload:
            return None
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        try:
            return MarketEventCandidate.model_validate(data)
        except ValueError:
            return None

    @staticmethod
    def _validate_candidate(
        candidate: MarketEventCandidate,
        group: Sequence[Article],
    ) -> MarketEventCandidate:
        """Reject unsupported or inadequately evidenced events before domain construction."""
        if not group:
            raise IntelligenceError("A MarketEvent must have at least one source Article.")
        source_ids = {article.id for article in group}
        candidate_ids = set(candidate.source_article_ids)
        if not source_ids.issuperset(candidate_ids):
            raise IntelligenceError(
                "Candidate provenance references Article IDs not present in the evidence set."
            )
        if any(item not in source_ids for item in candidate_ids):
            raise IntelligenceError(
                "Candidate provenance must be limited to the supplied Articles."
            )
        if len(candidate.summary) < 100:
            raise IntelligenceError(
                "MarketEvent summary must exceed the minimum evidence threshold."
            )
        summary_text = candidate.summary.lower()
        if any(token in summary_text for token in ("i think", "probably", "maybe", "possibly")):
            raise IntelligenceError(
                "MarketEvent summary includes unsupported speculative language."
            )
        return candidate


__all__ = ["EventSynthesiser", "MarketEventCandidate", "SynthesisedMarketEvent"]
