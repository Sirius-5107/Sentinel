"""Add PostgreSQL full-text indexes and versioned event vectors."""

from alembic import op
import sqlalchemy as sa

revision = "20261207_knowledge_search"
down_revision = "20261206_knowledge_identity"
branch_labels = None
depends_on = None

_DOCUMENTS = (
    ("market_events", "english", "title || ' ' || summary"),
    ("companies", "simple", "name || ' ' || coalesce(ticker, '') || ' ' || coalesce(isin, '')"),
    ("people", "simple", "name || ' ' || coalesce(organization_name, '')"),
    ("organizations", "simple", "name || ' ' || coalesce(abbreviation, '')"),
    ("themes", "simple", "name"),
)


def upgrade() -> None:
    """Enable PostgreSQL retrieval while allowing SQLite development migrations."""
    op.add_column("market_events", sa.Column("ingestion_key", sa.String(80), nullable=True))
    op.create_index(
        "uq_market_event_ingestion_key", "market_events", ["ingestion_key"], unique=True
    )
    op.add_column("organizations", sa.Column("abbreviation", sa.String(20), nullable=True))
    op.create_index("uq_organization_abbreviation", "organizations", ["abbreviation"], unique=True)
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    for table, config, document in _DOCUMENTS:
        op.execute(
            f"CREATE INDEX ix_{table}_knowledge_fts ON {table} "
            f"USING gin (to_tsvector('{config}', {document}))"
        )
    op.execute("""
        CREATE TABLE market_event_embeddings (
            market_event_id varchar(36) NOT NULL REFERENCES market_events(id) ON DELETE CASCADE,
            model varchar(128) NOT NULL,
            content_hash varchar(32) NOT NULL,
            embedding vector(3072) NOT NULL,
            PRIMARY KEY (market_event_id, model)
        )
    """)
    for table, column in (
        ("article_market_event", "market_event_id"),
        ("market_event_company", "company_id"),
        ("market_event_person", "person_id"),
        ("market_event_organization", "organization_id"),
        ("market_event_theme", "theme_id"),
    ):
        op.create_index(f"ix_{table}_{column}", table, [column])


def downgrade() -> None:
    """Remove retrieval objects and leave the shared vector extension installed."""
    op.drop_index("uq_market_event_ingestion_key", table_name="market_events")
    op.drop_column("market_events", "ingestion_key")
    if op.get_bind().dialect.name == "postgresql":
        for table, column in (
            ("article_market_event", "market_event_id"),
            ("market_event_company", "company_id"),
            ("market_event_person", "person_id"),
            ("market_event_organization", "organization_id"),
            ("market_event_theme", "theme_id"),
        ):
            op.drop_index(f"ix_{table}_{column}", table_name=table)
        op.execute("DROP TABLE market_event_embeddings")
        for table, _, _ in _DOCUMENTS:
            op.drop_index(f"ix_{table}_knowledge_fts", table_name=table)
    op.drop_index("uq_organization_abbreviation", table_name="organizations")
    op.drop_column("organizations", "abbreviation")
