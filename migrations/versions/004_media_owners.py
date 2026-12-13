"""Track ownership of new media. Preexisting files retain legacy access."""
from alembic import op

revision = '004_media_owners'
down_revision = '003_object_storage'
branch_labels = None
depends_on = None


def upgrade():
    from app.schema_version import MEDIA_OWNERS, TASK_LOG_INDEX

    op.execute(MEDIA_OWNERS)
    op.execute(TASK_LOG_INDEX)
    op.execute("INSERT INTO schema_migrations(version) VALUES(15)")
    op.execute("UPDATE meta SET value='15' WHERE key='schema_version'")


def downgrade():
    raise RuntimeError('降级会丢失媒体归属。请恢复与旧版本匹配的数据库及媒体快照')
