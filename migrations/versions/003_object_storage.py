"""Encrypted object storage and twelve-hour media retention."""
from alembic import op

revision = '003_object_storage'
down_revision = '002_durable_tasks'
branch_labels = None
depends_on = None


def upgrade():
    from app.storage_schema import STATEMENTS
    for statement in STATEMENTS:
        op.execute(statement)
    op.execute('INSERT INTO schema_migrations(version) VALUES(14)')
    op.execute("UPDATE meta SET value='14' WHERE key='schema_version'")


def downgrade():
    raise RuntimeError('存储记录包含待清理对象，不得删除；请停止服务并整体恢复备份')
