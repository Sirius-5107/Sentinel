"""Resolve typed mentions using explicit identity evidence."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from sentinel.db.models import CompanyORM, OrganizationORM, PersonORM, ThemeORM
from sentinel.db.repository import (
    CompanyRepository,
    OrganizationRepository,
    PersonRepository,
    ThemeRepository,
    _normalise_entity_name,
)
from sentinel.processing.extractor import ExtractedEntity
from sentinel_core.enums import EntityType
from sentinel_core.models import Company, Organization, Person, Theme

KnowledgeRecord = Company | Person | Organization | Theme


@dataclass(frozen=True)
class EntityResolution:
    """A resolved entity, or an unresolved mention requiring better evidence."""

    mention: ExtractedEntity
    entity: KnowledgeRecord | None
    created: bool


class EntityResolver:
    """Resolve identifiers first and avoid guessing between conflicting records."""

    def __init__(
        self,
        *,
        companies: CompanyRepository,
        people: PersonRepository | None = None,
        organizations: OrganizationRepository | None = None,
        themes: ThemeRepository | None = None,
    ) -> None:
        """Bind repositories for the knowledge database."""
        self._companies = companies
        # All repositories must refer to the same database as companies.
        del people, organizations, themes

    @staticmethod
    def validate_mention(mention: ExtractedEntity) -> str:
        """Validate mention type, name and optional identity evidence."""
        if not isinstance(mention.entity_type, EntityType):
            raise ValueError(f"Unsupported entity type: {mention.entity_type!r}.")
        if mention.entity_type not in (
            EntityType.COMPANY,
            EntityType.PERSON,
            EntityType.ORGANIZATION,
            EntityType.THEME,
        ):
            raise ValueError(f"Entity type {mention.entity_type.value!r} is not resolvable.")
        name = " ".join(mention.name.split())
        if not name:
            raise ValueError("Extracted entity name must contain non-whitespace characters.")
        if mention.entity_type != EntityType.COMPANY and (mention.ticker or mention.isin):
            raise ValueError("Ticker and ISIN are only supported for company mentions.")
        if mention.entity_type != EntityType.PERSON and mention.organization_name is not None:
            raise ValueError("Organization context is only supported for person mentions.")
        if mention.organization_name is not None and not mention.organization_name.strip():
            raise ValueError("Organization context must not be blank.")
        if mention.entity_type == EntityType.COMPANY:
            Company(name=name, ticker=mention.ticker, isin=mention.isin)
        elif mention.entity_type == EntityType.PERSON:
            Person(full_name=name, organization_name=mention.organization_name)
        return name

    def resolve(
        self, mention: ExtractedEntity, *, session: Session | None = None
    ) -> EntityResolution:
        """Resolve within a serialized transaction or an existing ingestion transaction."""
        name = self.validate_mention(mention)
        if session is not None:
            return self._resolve_in_session(mention, name, session)
        with self._companies.transaction() as session:
            return self._resolve_in_session(mention, name, session)

    @staticmethod
    def _resolve_in_session(
        mention: ExtractedEntity, name: str, session: Session
    ) -> EntityResolution:
        normalized = _normalise_entity_name(name)
        if mention.entity_type == EntityType.COMPANY:
            rows = list(session.scalars(select(CompanyORM)).all())
            names = [row for row in rows if _normalise_entity_name(row.name) == normalized]
            ids = [
                row
                for row in rows
                if (mention.ticker is not None and row.ticker == mention.ticker)
                or (mention.isin is not None and row.isin == mention.isin)
            ]
            if len(ids) > 1:
                return EntityResolution(mention, None, False)
            if ids:
                row = ids[0]
                if (mention.ticker and row.ticker and mention.ticker != row.ticker) or (
                    mention.isin and row.isin and mention.isin != row.isin
                ):
                    return EntityResolution(mention, None, False)
                return EntityResolution(mention, row.to_domain(), False)
            if names and (mention.ticker or mention.isin):
                # An unverified name match cannot establish an identifier.
                return EntityResolution(mention, None, False)
            if len(names) == 1:
                return EntityResolution(mention, names[0].to_domain(), False)
            if names:
                return EntityResolution(mention, None, False)
            new_row = CompanyORM.from_domain(
                Company(name=name, ticker=mention.ticker, isin=mention.isin)
            )
        elif mention.entity_type == EntityType.PERSON:
            rows = list(session.scalars(select(PersonORM)).all())
            names = [row for row in rows if _normalise_entity_name(row.name) == normalized]
            if mention.organization_name:
                context = _normalise_entity_name(mention.organization_name)
                matches = [
                    row
                    for row in names
                    if row.organization_name
                    and _normalise_entity_name(row.organization_name) == context
                ]
                if len(matches) == 1:
                    return EntityResolution(mention, matches[0].to_domain(), False)
                if matches or any(not row.organization_name for row in names):
                    return EntityResolution(mention, None, False)
            elif len(names) == 1:
                return EntityResolution(mention, names[0].to_domain(), False)
            elif names:
                return EntityResolution(mention, None, False)
            new_row = PersonORM.from_domain(
                Person(full_name=name, organization_name=mention.organization_name)
            )
        else:
            model = OrganizationORM if mention.entity_type == EntityType.ORGANIZATION else ThemeORM
            rows = [
                row
                for row in session.scalars(select(model)).all()
                if _normalise_entity_name(row.name) == normalized
                or (
                    isinstance(row, OrganizationORM)
                    and row.abbreviation
                    and _normalise_entity_name(row.abbreviation) == normalized
                )
            ]
            if len(rows) == 1:
                return EntityResolution(mention, rows[0].to_domain(), False)
            if rows or mention.entity_type == EntityType.THEME:
                return EntityResolution(mention, None, False)
            new_row = OrganizationORM.from_domain(Organization(name=name))
        session.add(new_row)
        session.flush()
        return EntityResolution(mention, new_row.to_domain(), True)


__all__ = ["EntityResolution", "EntityResolver"]
