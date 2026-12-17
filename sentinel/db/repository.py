"""Repositories for persisting application-domain data."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TypeVar, cast
import uuid

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from sentinel.db.models import (
    ArticleORM,
    CompanyORM,
    DailyReportORM,
    MarketEventORM,
    OrganizationORM,
    PersonORM,
    ReportSectionORM,
    SourceORM,
    ThemeORM,
)
from sentinel_core.models.article import Article
from sentinel_core.models.company import Company
from sentinel_core.models.daily_report import DailyReport
from sentinel_core.models.market_event import MarketEvent
from sentinel_core.models.organization import Organization
from sentinel_core.models.person import Person
from sentinel_core.models.report_section import ReportSection
from sentinel_core.models.source import Source
from sentinel_core.models.theme import Theme

KnowledgeEntityT = TypeVar("KnowledgeEntityT", CompanyORM, PersonORM, OrganizationORM, ThemeORM)


@contextmanager
def _knowledge_transaction(session_factory: Callable[[], Session]) -> Iterator[Session]:
    """Serialize knowledge resolution and its relationship writes per database."""
    with session_factory() as session, session.begin():
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            session.execute(text("SELECT pg_advisory_xact_lock(1397050964)"))
        elif dialect == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        else:
            raise ValueError(f"Knowledge resolution does not support database dialect {dialect}.")
        yield session


def _normalise_entity_name(name: str) -> str:
    """Normalize whitespace and case for deterministic typed-name identity."""
    return " ".join(name.split()).casefold()


def _find_by_normalised_name[EntityORMT: (CompanyORM, PersonORM, OrganizationORM, ThemeORM)](
    session: Session,
    model: type[EntityORMT],
    name: str,
) -> EntityORMT | None:
    """Find one typed row by normalized name, rejecting ambiguous legacy identities."""
    normalized = _normalise_entity_name(name)
    # ponytail: portable internal-whitespace matching scans the typed table; add an index only if
    # entity volume justifies a schema change.
    matches = [
        row
        for row in session.scalars(select(model)).all()
        if _normalise_entity_name(row.name) == normalized
    ]
    if len(matches) > 1:
        raise ValueError(f"Multiple {model.__name__} records match normalized name {name!r}.")
    return matches[0] if matches else None


def _with_new_relationships[RelationshipT: (CompanyORM, PersonORM, OrganizationORM, ThemeORM)](
    existing: Sequence[RelationshipT],
    additions: Sequence[RelationshipT],
) -> list[RelationshipT]:
    """Return existing relationships plus new rows, preserving order and uniqueness."""
    result = list(existing)
    known_ids = {row.id for row in result}
    for row in additions:
        if row.id not in known_ids:
            result.append(row)
            known_ids.add(row.id)
    return result


class DuplicateArticleError(ValueError):
    """Raised when a persisted Article would violate URL or content-hash uniqueness."""


class SourceRepository:
    """Application-layer persistence for Source records."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """Create a repository using a SQLAlchemy session factory."""
        self._session_factory = session_factory

    def save_source(self, source: Source) -> Source:
        """Save a source or return the existing persisted row for the same name."""
        with self._session_factory() as session:
            existing = session.scalar(select(SourceORM).where(SourceORM.name == source.name))
            if existing is not None:
                return existing.to_domain()

            orm = SourceORM.from_domain(source)
            session.add(orm)
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise DuplicateArticleError("Source name already exists in the database.") from exc
            session.refresh(orm)
            return orm.to_domain()

    def get_by_name(self, name: str) -> Source | None:
        """Return a persisted source by name, if it exists."""
        with self._session_factory() as session:
            row = session.scalar(select(SourceORM).where(SourceORM.name == name))
            return row.to_domain() if row is not None else None


class ArticleRepository:
    """Application-layer persistence for Article records."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """Create a repository using a SQLAlchemy session factory."""
        self._session_factory = session_factory

    def save_article(self, article: Article) -> Article:
        """Persist a new article unless URL or hash already exists."""
        with self._session_factory() as session:
            if (
                session.scalar(select(ArticleORM.id).where(ArticleORM.url == str(article.url)))
                is not None
            ):
                raise DuplicateArticleError(f"Article URL already exists: {article.url}")

            if (
                session.scalar(
                    select(ArticleORM.id).where(ArticleORM.content_hash == article.content_hash)
                )
                is not None
            ):
                raise DuplicateArticleError(
                    f"Article content hash already exists: {article.content_hash}"
                )

            orm = ArticleORM.from_domain(article)
            session.add(orm)
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise DuplicateArticleError(
                    "Article duplicate rejected by database uniqueness constraint."
                ) from exc
            session.refresh(orm)
            return orm.to_domain()

    def get_by_url(self, url: str) -> Article | None:
        """Return a persisted article by URL, if it exists."""
        with self._session_factory() as session:
            row = session.scalar(select(ArticleORM).where(ArticleORM.url == url))
            return row.to_domain() if row is not None else None

    def get_by_content_hash(self, content_hash: str) -> Article | None:
        """Return a persisted article by content hash, if it exists."""
        with self._session_factory() as session:
            row = session.scalar(select(ArticleORM).where(ArticleORM.content_hash == content_hash))
            return row.to_domain() if row is not None else None


class CompanyRepository:
    """Persist Company records with deterministic exact-name identity."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """Create a repository using the configured SQLAlchemy session factory."""
        self._session_factory = session_factory

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        """Open a serialized knowledge transaction."""
        with _knowledge_transaction(self._session_factory) as session:
            yield session

    def save_company(self, company: Company) -> Company:
        """Save a company or return the existing record for the same name."""
        with _knowledge_transaction(self._session_factory) as session:
            existing = list(
                session.scalars(select(CompanyORM).where(CompanyORM.name == company.name))
            )
            if len(existing) > 1:
                raise ValueError(f"Ambiguous company name: {company.name}")
            if existing:
                row = existing[0]
                if (company.ticker and company.ticker != row.ticker) or (
                    company.isin and company.isin != row.isin
                ):
                    raise ValueError(
                        f"Company identity conflicts with existing name: {company.name}"
                    )
                return row.to_domain()
            orm = CompanyORM.from_domain(company)
            session.add(orm)
            session.flush()
            return orm.to_domain()

    def get_by_normalized_name(self, name: str) -> Company | None:
        """Return the unique Company matching a normalized exact name."""
        with self._session_factory() as session:
            row = _find_by_normalised_name(session, CompanyORM, name)
            return row.to_domain() if row is not None else None


class PersonRepository:
    """Persist Person records with deterministic exact-name identity."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """Create a repository using the configured SQLAlchemy session factory."""
        self._session_factory = session_factory

    def save_person(self, person: Person) -> Person:
        """Save a person or return the existing record for the same name."""
        with _knowledge_transaction(self._session_factory) as session:
            existing = list(
                session.scalars(select(PersonORM).where(PersonORM.name == person.full_name))
            )
            if person.organization_name:
                matching = [
                    row
                    for row in existing
                    if row.organization_name
                    and _normalise_entity_name(row.organization_name)
                    == _normalise_entity_name(person.organization_name)
                ]
                if any(not row.organization_name for row in existing):
                    raise ValueError(f"Ambiguous person name: {person.full_name}")
            else:
                matching = existing
            if len(matching) > 1:
                raise ValueError(f"Ambiguous person name: {person.full_name}")
            if matching:
                return matching[0].to_domain()
            orm = PersonORM.from_domain(person)
            session.add(orm)
            session.flush()
            return orm.to_domain()

    def get_by_normalized_name(self, name: str) -> Person | None:
        """Return the unique Person matching a normalized exact name."""
        with self._session_factory() as session:
            row = _find_by_normalised_name(session, PersonORM, name)
            return row.to_domain() if row is not None else None


class OrganizationRepository:
    """Persist Organization records with deterministic exact-name identity."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """Create a repository using the configured SQLAlchemy session factory."""
        self._session_factory = session_factory

    def save_organization(self, organization: Organization) -> Organization:
        """Save an organization or return the existing record for the same name."""
        with self._session_factory() as session:
            existing = session.scalar(
                select(OrganizationORM).where(OrganizationORM.name == organization.name)
            )
            if existing is not None:
                return existing.to_domain()
            orm = OrganizationORM.from_domain(organization)
            session.add(orm)
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise ValueError(f"Organization already exists: {organization.name}") from exc
            session.refresh(orm)
            return orm.to_domain()

    def get_by_normalized_name(self, name: str) -> Organization | None:
        """Return the unique Organization matching a normalized exact name."""
        with self._session_factory() as session:
            row = _find_by_normalised_name(session, OrganizationORM, name)
            return row.to_domain() if row is not None else None


class ThemeRepository:
    """Persist Theme records with deterministic exact-name identity."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """Create a repository using the configured SQLAlchemy session factory."""
        self._session_factory = session_factory

    def save_theme(self, theme: Theme) -> Theme:
        """Save a theme or return the existing record for the same name."""
        with self._session_factory() as session:
            existing = session.scalar(select(ThemeORM).where(ThemeORM.name == theme.name))
            if existing is not None:
                return existing.to_domain()
            orm = ThemeORM.from_domain(theme)
            session.add(orm)
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise ValueError(f"Theme already exists: {theme.name}") from exc
            session.refresh(orm)
            return orm.to_domain()

    def get_by_normalized_name(self, name: str) -> Theme | None:
        """Return the unique Theme matching a normalized exact name."""
        with self._session_factory() as session:
            row = _find_by_normalised_name(session, ThemeORM, name)
            return row.to_domain() if row is not None else None


class MarketEventRepository:
    """Persist a validated MarketEvent and its supporting Article provenance."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """Create a repository around the configured SQLAlchemy session factory."""
        self._session_factory = session_factory

    def save_market_event(
        self,
        event: MarketEvent,
        *,
        source_article_ids: Sequence[uuid.UUID],
    ) -> MarketEvent:
        """Persist a MarketEvent with its supporting Article provenance."""
        with self._session_factory() as session, session.begin():
            return self.save_in_session(session, event, source_article_ids=source_article_ids)

    @staticmethod
    def save_in_session(
        session: Session,
        event: MarketEvent,
        *,
        source_article_ids: Sequence[uuid.UUID],
        ingestion_key: str | None = None,
    ) -> MarketEvent:
        """Write the event and validated evidence as part of a caller-owned transaction."""
        normalized = list(dict.fromkeys(uuid.UUID(str(item)) for item in source_article_ids))
        if not normalized:
            raise ValueError("A persisted MarketEvent requires at least one supporting Article.")

        article_rows = session.scalars(
            select(ArticleORM).where(ArticleORM.id.in_([str(item) for item in normalized]))
        ).all()
        if len(article_rows) != len(normalized):
            found = {uuid.UUID(row.id) for row in article_rows}
            missing = [str(item) for item in normalized if item not in found]
            raise ValueError(
                "MarketEvent provenance references Article IDs that do not exist "
                f"in the database: {', '.join(missing)}"
            )

        if ingestion_key is not None:
            recorded = session.scalar(
                select(MarketEventORM).where(MarketEventORM.ingestion_key == ingestion_key)
            )
            if recorded is not None:
                if {article.id for article in recorded.articles} != {
                    row.id for row in article_rows
                }:
                    raise ValueError("Event replay key already has different evidence.")
                return recorded.to_domain()
        event_orm = session.get(MarketEventORM, str(event.id))
        if event_orm is None:
            event_orm = MarketEventORM.from_domain(event)
            event_orm.ingestion_key = ingestion_key
            session.add(event_orm)
        else:
            if ingestion_key is not None:
                if event_orm.ingestion_key not in (None, ingestion_key):
                    raise ValueError("MarketEvent already has a different replay key.")
                event_orm.ingestion_key = ingestion_key
            event_orm.title = event.title
            event_orm.summary = event.summary
            event_orm.asset_class = event.asset_class.value
            event_orm.region = event.region.value
            event_orm.sector = event.sector.value if event.sector is not None else None
            event_orm.severity = event.severity.value
            event_orm.sentiment = event.sentiment.value
            event_orm.sentiment_confidence = float(event.sentiment_confidence)
            event_orm.importance_score = float(event.importance_score)
            event_orm.importance_confidence = float(event.importance_confidence)
            event_orm.occurred_at = event.occurred_at
            event_orm.market_id = str(event.market_id) if event.market_id is not None else None
            event_orm.embedding_id = (
                str(event.embedding_id) if event.embedding_id is not None else None
            )
            event_orm.updated_at = event.updated_at

        event_orm.articles = list(article_rows)
        session.flush()
        return event_orm.to_domain()


class KnowledgeRepository:
    """Persist typed knowledge relationships around MarketEvents."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """Create a repository using the configured SQLAlchemy session factory."""
        self._session_factory = session_factory

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        """Commit an ingestion as one unit, or roll it back on failure."""
        with _knowledge_transaction(self._session_factory) as session:
            yield session

    @staticmethod
    def _normalise_ids(values: Sequence[uuid.UUID] | None) -> list[uuid.UUID]:
        if values is None:
            return []
        return list(dict.fromkeys(uuid.UUID(str(item)) for item in values))

    def _load_entity_rows(
        self,
        session: Session,
        model: type[KnowledgeEntityT],
        ids: Sequence[uuid.UUID],
        *,
        label: str,
    ) -> list[KnowledgeEntityT]:
        """Fetch entity rows, rejecting missing references deterministically."""
        if not ids:
            return []
        result = session.scalars(
            select(model).where(model.id.in_([str(item) for item in ids]))
        ).all()
        if len(result) != len(ids):
            found = {uuid.UUID(row.id) for row in result}
            missing = [str(item) for item in ids if item not in found]
            raise ValueError(f"{label} IDs not present in the database: {', '.join(missing)}")
        return list(cast("list[KnowledgeEntityT]", result))

    def save_market_event_knowledge(
        self,
        *,
        market_event_id: uuid.UUID,
        company_ids: Sequence[uuid.UUID] | None = None,
        person_ids: Sequence[uuid.UUID] | None = None,
        organization_ids: Sequence[uuid.UUID] | None = None,
        theme_ids: Sequence[uuid.UUID] | None = None,
        session: Session | None = None,
    ) -> MarketEvent:
        """Add typed-knowledge relationships to an existing MarketEvent."""
        if session is not None:
            return self._save_market_event_knowledge(
                session, market_event_id, company_ids, person_ids, organization_ids, theme_ids
            )
        with self._session_factory() as session:
            result = self._save_market_event_knowledge(
                session, market_event_id, company_ids, person_ids, organization_ids, theme_ids
            )
            session.commit()
            return result

    def _save_market_event_knowledge(
        self,
        session: Session,
        market_event_id: uuid.UUID,
        company_ids: Sequence[uuid.UUID] | None,
        person_ids: Sequence[uuid.UUID] | None,
        organization_ids: Sequence[uuid.UUID] | None,
        theme_ids: Sequence[uuid.UUID] | None,
    ) -> MarketEvent:
        event_orm = session.get(MarketEventORM, str(market_event_id))
        if event_orm is None:
            raise ValueError(f"MarketEvent {market_event_id} does not exist in the database.")
        if not event_orm.articles:
            raise ValueError(f"MarketEvent {market_event_id} has no supporting Articles.")

        companies = cast(
            "list[CompanyORM]",
            self._load_entity_rows(
                session,
                CompanyORM,
                self._normalise_ids(company_ids),
                label="Company",
            ),
        )
        people = cast(
            "list[PersonORM]",
            self._load_entity_rows(
                session,
                PersonORM,
                self._normalise_ids(person_ids),
                label="Person",
            ),
        )
        organizations = cast(
            "list[OrganizationORM]",
            self._load_entity_rows(
                session,
                OrganizationORM,
                self._normalise_ids(organization_ids),
                label="Organization",
            ),
        )
        themes = cast(
            "list[ThemeORM]",
            self._load_entity_rows(
                session,
                ThemeORM,
                self._normalise_ids(theme_ids),
                label="Theme",
            ),
        )

        event_orm.companies = _with_new_relationships(event_orm.companies, companies)
        event_orm.people = _with_new_relationships(event_orm.people, people)
        event_orm.organizations = _with_new_relationships(event_orm.organizations, organizations)
        event_orm.themes = _with_new_relationships(event_orm.themes, themes)

        return event_orm.to_domain()

    def save_company_theme_links(
        self,
        *,
        company_id: uuid.UUID,
        theme_ids: Sequence[uuid.UUID],
    ) -> Company:
        """Add Company ↔ Theme relationships idempotently."""
        with self._session_factory() as session:
            company_orm = session.get(CompanyORM, str(company_id))
            if company_orm is None:
                raise ValueError(f"Company {company_id} does not exist in the database.")
            themes = cast(
                "list[ThemeORM]",
                self._load_entity_rows(
                    session,
                    ThemeORM,
                    self._normalise_ids(theme_ids),
                    label="Theme",
                ),
            )
            company_orm.themes = _with_new_relationships(company_orm.themes, themes)
            session.commit()
            session.refresh(company_orm)
            return company_orm.to_domain()

    def save_company_person_links(
        self,
        *,
        company_id: uuid.UUID,
        person_ids: Sequence[uuid.UUID],
    ) -> Company:
        """Add Company ↔ Person relationships idempotently."""
        with self._session_factory() as session:
            company_orm = session.get(CompanyORM, str(company_id))
            if company_orm is None:
                raise ValueError(f"Company {company_id} does not exist in the database.")
            people = cast(
                "list[PersonORM]",
                self._load_entity_rows(
                    session,
                    PersonORM,
                    self._normalise_ids(person_ids),
                    label="Person",
                ),
            )
            company_orm.people = _with_new_relationships(company_orm.people, people)
            session.commit()
            session.refresh(company_orm)
            return company_orm.to_domain()

    def save_person_organization_links(
        self,
        *,
        person_id: uuid.UUID,
        organization_ids: Sequence[uuid.UUID],
    ) -> Person:
        """Add Person ↔ Organization relationships idempotently."""
        with self._session_factory() as session:
            person_orm = session.get(PersonORM, str(person_id))
            if person_orm is None:
                raise ValueError(f"Person {person_id} does not exist in the database.")
            organizations = cast(
                "list[OrganizationORM]",
                self._load_entity_rows(
                    session,
                    OrganizationORM,
                    self._normalise_ids(organization_ids),
                    label="Organization",
                ),
            )
            person_orm.organizations = _with_new_relationships(
                person_orm.organizations, organizations
            )
            session.commit()
            session.refresh(person_orm)
            return person_orm.to_domain()


class ReportSectionRepository:
    """Persist a ReportSection and the MarketEvent membership relation."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """Create a repository around the configured SQLAlchemy session factory."""
        self._session_factory = session_factory

    def save_report_section(
        self,
        section: ReportSection,
        *,
        market_event_ids: Sequence[uuid.UUID],
    ) -> ReportSection:
        """Persist a report section with its supporting MarketEvents."""
        normalized = list(dict.fromkeys(uuid.UUID(str(item)) for item in market_event_ids))
        if not normalized:
            raise ValueError("A persisted ReportSection requires at least one MarketEvent.")

        with self._session_factory() as session:
            event_rows = session.scalars(
                select(MarketEventORM).where(
                    MarketEventORM.id.in_([str(item) for item in normalized])
                )
            ).all()
            if len(event_rows) != len(normalized):
                found = {uuid.UUID(row.id) for row in event_rows}
                missing = [str(item) for item in normalized if item not in found]
                raise ValueError(
                    "ReportSection provenance references MarketEvent IDs not present "
                    f"in the database: {', '.join(missing)}"
                )

            section_orm = session.get(ReportSectionORM, str(section.id))
            if section_orm is None:
                section_orm = ReportSectionORM.from_domain(section)
                session.add(section_orm)
            else:
                section_orm.report_id = str(section.report_id)
                section_orm.title = section.title
                section_orm.order = section.order
                section_orm.content = section.content
                section_orm.theme_id = (
                    str(section.theme_id) if section.theme_id is not None else None
                )
                section_orm.asset_class = (
                    section.asset_class.value if section.asset_class is not None else None
                )
                section_orm.region = section.region.value if section.region is not None else None
                section_orm.word_count = section.word_count
                section_orm.event_count = section.event_count
                section_orm.updated_at = section.updated_at

            section_orm.market_events = list(event_rows)
            session.commit()
            session.refresh(section_orm)
            return section_orm.to_domain()


class DailyBriefRepository:
    """Persist a report, sections, and provenance across the intelligence chain."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """Create a repository around the configured SQLAlchemy session factory."""
        self._session_factory = session_factory

    def save_daily_report(
        self,
        report: DailyReport,
        *,
        sections: Sequence[ReportSection],
        section_event_ids: Mapping[uuid.UUID, Sequence[uuid.UUID]] | None = None,
        event_article_ids: Mapping[uuid.UUID, Sequence[uuid.UUID]] | None = None,
    ) -> DailyReport:
        """Persist the whole brief while maintaining the article/event/section chain."""
        with self._session_factory() as session:
            report_orm = session.get(DailyReportORM, str(report.id))
            if report_orm is None:
                report_orm = DailyReportORM.from_domain(report)
                session.add(report_orm)
            else:
                report_orm.report_type = report.report_type.value
                report_orm.status = report.status.value
                report_orm.coverage_date = report.coverage_date
                report_orm.title = report.title
                report_orm.executive_summary = report.executive_summary
                report_orm.pipeline_run_id = (
                    str(report.pipeline_run_id) if report.pipeline_run_id is not None else None
                )
                report_orm.article_count = report.article_count
                report_orm.event_count = report.event_count
                report_orm.published_at = report.published_at
                report_orm.notion_page_id = report.notion_page_id
                report_orm.error_message = report.error_message
                report_orm.updated_at = report.updated_at

            for section in sections:
                section_orm = session.get(ReportSectionORM, str(section.id))
                if section_orm is None:
                    section_orm = ReportSectionORM.from_domain(section)
                    session.add(section_orm)
                else:
                    section_orm.report_id = str(section.report_id)
                    section_orm.title = section.title
                    section_orm.order = section.order
                    section_orm.content = section.content
                    section_orm.theme_id = (
                        str(section.theme_id) if section.theme_id is not None else None
                    )
                    section_orm.asset_class = (
                        section.asset_class.value if section.asset_class is not None else None
                    )
                    section_orm.region = (
                        section.region.value if section.region is not None else None
                    )
                    section_orm.word_count = section.word_count
                    section_orm.event_count = section.event_count
                    section_orm.updated_at = section.updated_at

                section_orm.report = report_orm
                if section_event_ids is not None:
                    event_ids = list(section_event_ids.get(section.id, ()))
                    if event_ids:
                        market_event_rows = session.scalars(
                            select(MarketEventORM).where(
                                MarketEventORM.id.in_([str(item) for item in event_ids])
                            )
                        ).all()
                        if len(market_event_rows) != len(set(event_ids)):
                            known_ids = {row.id for row in market_event_rows}
                            missing = [
                                str(item) for item in set(event_ids) if str(item) not in known_ids
                            ]
                            raise ValueError(
                                "Section provenance references MarketEvent IDs not "
                                f"present in the database: {', '.join(missing)}"
                            )
                        section_orm.market_events = list(market_event_rows)

            if event_article_ids is not None:
                for event_id, article_ids in event_article_ids.items():
                    normalized = list(dict.fromkeys(uuid.UUID(str(item)) for item in article_ids))
                    if not normalized:
                        continue
                    market_event_orm = session.get(MarketEventORM, str(event_id))
                    if market_event_orm is None:
                        raise ValueError(
                            "Report provenance references MarketEvent "
                            f"{event_id} without a persisted row."
                        )
                    article_rows = session.scalars(
                        select(ArticleORM).where(
                            ArticleORM.id.in_([str(item) for item in normalized])
                        )
                    ).all()
                    if len(article_rows) != len(normalized):
                        found = {uuid.UUID(row.id) for row in article_rows}
                        missing = [str(item) for item in normalized if item not in found]
                        raise ValueError(
                            "Daily brief provenance references Article IDs not present "
                            f"in the database: {', '.join(missing)}"
                        )
                    market_event_orm.articles = list(article_rows)

            session.commit()
            session.refresh(report_orm)
            return report_orm.to_domain()
