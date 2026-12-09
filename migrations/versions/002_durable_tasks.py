"""Durable tasks and cross-process request identity."""
from alembic import op

revision = '002_durable_tasks'
down_revision = '001_postgres_baseline'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''CREATE TABLE tasks (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
        created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL,
        owner_id TEXT NOT NULL DEFAULT 'legacy-admin', request_key TEXT UNIQUE, request_hash TEXT,
        worker_id TEXT, version BIGINT NOT NULL DEFAULT 1, payload_json TEXT NOT NULL)''')
    op.execute('CREATE INDEX idx_tasks_status_created ON tasks(status,created_at)')
    op.execute('CREATE INDEX idx_tasks_owner_created ON tasks(owner_id,created_at)')
    op.execute('INSERT INTO schema_migrations(version) VALUES(13)')
    op.execute("UPDATE meta SET value='13' WHERE key='schema_version'")


def downgrade():
    raise RuntimeError('任务历史不可自动删除，请用备份回滚')
