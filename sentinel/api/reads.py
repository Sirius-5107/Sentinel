"""Read the persisted evidence and publication records for the HTTP API."""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, HttpUrl, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session, load_only, selectinload

from sentinel.db.models import (
    ArticleORM,
    CompanyORM,
    DailyReportORM,
    MarketEventORM,
    OrganizationORM,
    PersonORM,
    ReportSectionORM,
    ThemeORM,
)
from sentinel_core.enums import (
    ArticleStatus,
    AssetClass,
    MarketRegion,
    ReportStatus,
    ReportType,
    Sector,
)
from sentinel_core.models import (
    Company,
    MarketEvent,
    Organization,
    Person,
    ReportSection,
    Theme,
)


class ArticleRef(BaseModel):
    """A link to a supporting article."""

    id: UUID
    title: str
    url: HttpUrl


class ArticleSummary(ArticleRef):
    """Article metadata returned by the collection endpoint."""

    source_id: UUID
    summary: str | None
    published_at: datetime | None
    fetched_at: datetime
    language: str
    status: ArticleStatus
    asset_class: AssetClass | None
    region: MarketRegion | None
    sector: Sector | None

    @field_validator("published_at", "fetched_at")
    @classmethod
    def _normalize_stored_time(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        # SQLite returns naive datetimes for columns stored in UTC.
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class ArticleDetail(ArticleSummary):
    """Article metadata and the stored text."""

    content: str | None


class EventRead(BaseModel):
    """A market event and links to its evidence."""

    event: MarketEvent
    articles: list[ArticleRef]


class BriefSectionRead(BaseModel):
    """A brief section and IDs of its supporting events."""

    section: ReportSection
    event_ids: list[UUID]


class BriefSummary(BaseModel):
    """Public metadata for a stored brief."""

    id: UUID
    report_type: ReportType
    status: ReportStatus
    coverage_date: date
    title: str | None
    executive_summary: str | None
    article_count: int
    event_count: int
    published_at: datetime | None
    notion_page_id: str | None
    created_at: datetime
    updated_at: datetime


class BriefRead(BaseModel):
    """A persisted brief with its ordered sections."""

    brief: BriefSummary
    sections: list[BriefSectionRead]


class EntityKind(StrEnum):
    """The persisted types available by entity ID."""

    COMPANY = "company"
    PERSON = "person"
    ORGANIZATION = "organization"
    THEME = "theme"


type Entity = Company | Person | Organization | Theme

_ENTITY_MODELS = {
    EntityKind.COMPANY: CompanyORM,
    EntityKind.PERSON: PersonORM,
    EntityKind.ORGANIZATION: OrganizationORM,
    EntityKind.THEME: ThemeORM,
}
_ARTICLE_SUMMARY_COLUMNS = (
    ArticleORM.id,
    ArticleORM.title,
    ArticleORM.url,
    ArticleORM.source_id,
    ArticleORM.summary,
    ArticleORM.published_at,
    ArticleORM.fetched_at,
    ArticleORM.language,
    ArticleORM.status,
    ArticleORM.asset_class,
    ArticleORM.region,
    ArticleORM.sector,
)
_EVENT_ARTICLE_REFS = selectinload(MarketEventORM.articles).load_only(
    ArticleORM.id, ArticleORM.title, ArticleORM.url
)


def list_articles(session: Session, *, limit: int, offset: int) -> list[ArticleSummary]:
    """Return articles in reverse retrieval order without loading the full text."""
    rows = session.scalars(
        select(ArticleORM)
        .options(load_only(*_ARTICLE_SUMMARY_COLUMNS))
        .order_by(ArticleORM.fetched_at.desc(), ArticleORM.id)
        .limit(limit)
        .offset(offset)
    )
    return [ArticleSummary.model_validate(row, from_attributes=True) for row in rows]


def get_article(session: Session, article_id: UUID) -> ArticleDetail | None:
    """Find one article and its stored text."""
    row = session.get(ArticleORM, str(article_id))
    return ArticleDetail.model_validate(row, from_attributes=True) if row is not None else None


def _event_read(row: MarketEventORM) -> EventRead:
    return EventRead(
        event=row.to_domain(),
        articles=[
            ArticleRef.model_validate(article, from_attributes=True)
            for article in sorted(row.articles, key=lambda article: article.id)
        ],
    )


def list_events(session: Session, *, limit: int, offset: int) -> list[EventRead]:
    """Return recent market events with their source links."""
    rows = session.scalars(
        select(MarketEventORM)
        .options(_EVENT_ARTICLE_REFS)
        .order_by(MarketEventORM.occurred_at.desc(), MarketEventORM.id)
        .limit(limit)
        .offset(offset)
    )
    return [_event_read(row) for row in rows]


def get_event(session: Session, event_id: UUID) -> EventRead | None:
    """Find one market event and its evidence links."""
    row = session.get(MarketEventORM, str(event_id), options=[_EVENT_ARTICLE_REFS])
    return _event_read(row) if row is not None else None


def _brief_summary(row: DailyReportORM) -> BriefSummary:
    return BriefSummary.model_validate(row.to_domain(), from_attributes=True)


def list_briefs(session: Session, *, limit: int, offset: int) -> list[BriefSummary]:
    """Return persisted brief metadata in reverse coverage date order."""
    rows = session.scalars(
        select(DailyReportORM)
        .order_by(DailyReportORM.coverage_date.desc(), DailyReportORM.id)
        .limit(limit)
        .offset(offset)
    )
    return [_brief_summary(row) for row in rows]


def get_brief(session: Session, brief_id: UUID) -> BriefRead | None:
    """Find a brief with its ordered report sections and event references."""
    row = session.get(
        DailyReportORM,
        str(brief_id),
        options=[
            selectinload(DailyReportORM.sections)
            .selectinload(ReportSectionORM.market_events)
            .load_only(MarketEventORM.id)
        ],
    )
    if row is None:
        return None
    return BriefRead(
        brief=_brief_summary(row),
        sections=[
            BriefSectionRead(
                section=section.to_domain(),
                event_ids=[
                    UUID(event.id)
                    for event in sorted(section.market_events, key=lambda event: event.id)
                ],
            )
            for section in sorted(row.sections, key=lambda section: (section.order, section.id))
        ],
    )


def list_entities(session: Session, kind: EntityKind, *, limit: int, offset: int) -> list[Entity]:
    """Return one entity type in name and ID order."""
    model = _ENTITY_MODELS[kind]
    rows = session.scalars(select(model).order_by(model.name, model.id).limit(limit).offset(offset))
    return [row.to_domain() for row in rows]


def get_entity(session: Session, kind: EntityKind, entity_id: UUID) -> Entity | None:
    """Find a particular entity by type and ID."""
    row = session.get(_ENTITY_MODELS[kind], str(entity_id))
    return row.to_domain() if row is not None else None
