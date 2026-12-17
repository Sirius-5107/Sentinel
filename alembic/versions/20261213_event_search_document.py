"""Store event search vectors so broad queries can rank without reparsing text."""

from alembic import op

revision = "20261213_event_search_document"
down_revision = "20261207_knowledge_search"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Materialize the same English document used by the original index."""
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        ALTER TABLE market_events ADD COLUMN search_document tsvector
        GENERATED ALWAYS AS (to_tsvector('english'::regconfig, title || ' ' || summary)) STORED
    """)
    op.drop_index("ix_market_events_knowledge_fts", table_name="market_events")
    op.create_index(
        "ix_market_events_knowledge_fts",
        "market_events",
        ["search_document"],
        postgresql_using="gin",
    )


def downgrade() -> None:
    """Restore text search with the original expression index."""
    if op.get_bind().dialect.name != "postgresql":
        return
    op.drop_index("ix_market_events_knowledge_fts", table_name="market_events")
    op.drop_column("market_events", "search_document")
    op.execute("""
        CREATE INDEX ix_market_events_knowledge_fts ON market_events
        USING gin (to_tsvector('english', title || ' ' || summary))
    """)
