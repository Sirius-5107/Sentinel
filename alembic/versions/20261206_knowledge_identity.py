"""Persist identity evidence and allow distinct entities to share names.

Revision ID: 20261206_knowledge_identity
Revises: 20260915_phase5_knowledge_persistence
"""

from alembic import op
import sqlalchemy as sa

revision = "20261206_knowledge_identity"
down_revision = "20260915_phase5_knowledge_persistence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add identity fields without merging existing records."""
    with op.batch_alter_table("companies") as batch:
        batch.drop_constraint("uq_company_name", type_="unique")
        batch.add_column(sa.Column("ticker", sa.String(21), nullable=True))
        batch.add_column(sa.Column("isin", sa.String(12), nullable=True))
        batch.create_unique_constraint("uq_company_ticker", ["ticker"])
        batch.create_unique_constraint("uq_company_isin", ["isin"])
    with op.batch_alter_table("people") as batch:
        batch.drop_constraint("uq_person_name", type_="unique")
        batch.add_column(sa.Column("organization_name", sa.String(300), nullable=True))


def downgrade() -> None:
    """Restore the old schema; duplicate names must first be reconciled."""
    with op.batch_alter_table("people") as batch:
        batch.drop_column("organization_name")
        batch.create_unique_constraint("uq_person_name", ["name"])
    with op.batch_alter_table("companies") as batch:
        batch.drop_constraint("uq_company_ticker", type_="unique")
        batch.drop_constraint("uq_company_isin", type_="unique")
        batch.drop_column("ticker")
        batch.drop_column("isin")
        batch.create_unique_constraint("uq_company_name", ["name"])
