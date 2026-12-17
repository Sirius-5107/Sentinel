"""Migration coverage for existing knowledge records."""

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, text


@pytest.mark.unit
def test_identity_upgrade_preserves_existing_knowledge(tmp_path) -> None:
    """The identity migration keeps legacy rows and permits same-name people."""
    url = f"sqlite:///{tmp_path / 'migration.db'}"
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "20260915_phase5_knowledge_persistence")
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO people (id, name, created_at, updated_at) "
                "VALUES ('1', 'Alex Smith', '2026-01-01', '2026-01-01')"
            )
        )
    command.upgrade(config, "head")
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO people (id, name, organization_name, created_at, updated_at) "
                "VALUES ('2', 'Alex Smith', 'Acme', '2026-01-01', '2026-01-01')"
            )
        )
        assert connection.execute(text("SELECT COUNT(*) FROM people")).scalar_one() == 2
    engine.dispose()
