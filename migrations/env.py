from alembic import context
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool


def run(connection):
    context.configure(connection=connection, target_metadata=None, transactional_ddl=True)
    with context.begin_transaction():
        context.run_migrations()


supplied = context.config.attributes.get('connection')
if supplied is not None:
    run(supplied)
else:
    from app.config import _base_settings
    url = _base_settings().database_url
    if not url.startswith(('postgresql://', 'postgres://')):
        raise RuntimeError('Alembic 管理 PostgreSQL；SQLite 使用应用内版本迁移')
    url = 'postgresql+psycopg://' + url.split('://', 1)[1]
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtextextended(current_database() || ':' || current_schema() || ':muse-migrations', 0))")
            run(connection)
    finally:
        engine.dispose()
