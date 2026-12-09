"""PostgreSQL baseline preserving the authorized-account v12 data model."""
from pathlib import Path
from alembic import op

revision = '001_postgres_baseline'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    source = Path(__file__).resolve().parents[1]/'baseline_postgres.sql'
    op.get_bind().exec_driver_sql(source.read_text())


def downgrade():
    raise RuntimeError('禁止自动删除业务表；请停止服务并恢复对应版本备份')
