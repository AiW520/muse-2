"""Preserve opening counters and record new success-based reservations."""
from alembic import op

revision = "005_success_accounting"
down_revision = "004_media_owners"
branch_labels = None
depends_on = None


def upgrade():
    from app.schema_version import BASELINE_SQL, USAGE_SCHEMA

    for statement in USAGE_SCHEMA:
        op.execute(statement)
    op.execute(BASELINE_SQL)
    op.execute("INSERT INTO schema_migrations(version) VALUES(16)")
    op.execute("UPDATE meta SET value='16' WHERE key='schema_version'")


def downgrade():
    raise RuntimeError("请先核清未结用量，再恢复匹配版本的完整备份")
