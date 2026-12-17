"""Lightweight extraction utilities for article entities."""

from __future__ import annotations

from dataclasses import dataclass
import re

from sentinel_core.enums import EntityType
from sentinel_core.models import Article


@dataclass(frozen=True)
class ExtractedEntity:
    """A named entity extracted from article text."""

    name: str
    entity_type: EntityType
    ticker: str | None = None
    isin: str | None = None
    organization_name: str | None = None


class EntityExtractor:
    """Extract company, person, and organisation references from article text."""

    @staticmethod
    async def extract(article: Article) -> list[ExtractedEntity]:
        """Extract entities using deterministic keyword and name matching."""
        text = "\n".join(part for part in (article.title, article.summary, article.content) if part)

        entities: list[ExtractedEntity] = []

        for person_name in (
            "Jerome Powell",
            "Janet Yellen",
            "Lagarde",
            "Elon Musk",
            "Tim Cook",
            "Sundar Pichai",
        ):
            if re.search(rf"(?<!\w){re.escape(person_name)}(?!\w)", text, re.IGNORECASE):
                entities.append(ExtractedEntity(name=person_name, entity_type=EntityType.PERSON))

        for company_name in (
            "Apple",
            "Microsoft",
            "NVIDIA",
            "Tesla",
            "Amazon",
            "Alphabet",
            "Meta",
            "Intel",
            "Goldman Sachs",
            "JPMorgan",
        ):
            name_pattern = rf"(?<!\w)(?i:{re.escape(company_name)})(?!\w)"
            if re.search(name_pattern, text):
                tickers = set(
                    re.findall(name_pattern + r"\s*\(([A-Z]{1,10}:[A-Z0-9.]{1,10})\)", text)
                )
                ticker = next(iter(tickers)) if len(tickers) == 1 else None
                if len(tickers) <= 1:
                    entities.append(
                        ExtractedEntity(company_name, EntityType.COMPANY, ticker=ticker)
                    )

        for org_name in (
            "Federal Reserve",
            "Federal Open Market Committee",
            "SEC",
            "ECB",
            "IMF",
            "BOE",
            "RBI",
            "World Bank",
            "BIS",
        ):
            flags = 0 if org_name.isupper() else re.IGNORECASE
            if re.search(rf"(?<!\w){re.escape(org_name)}(?!\w)", text, flags):
                entities.append(ExtractedEntity(name=org_name, entity_type=EntityType.ORGANIZATION))

        deduped: list[ExtractedEntity] = []
        seen: set[tuple[str, str]] = set()
        for entity in entities:
            key = (entity.name.lower(), entity.entity_type.value)
            if key not in seen:
                seen.add(key)
                deduped.append(entity)
        return deduped


__all__ = ["EntityExtractor", "ExtractedEntity"]
