"""Explicit transactional PostgreSQL migrations through Alembic."""
from pathlib import Path


def upgrade_postgres(url):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root/'alembic.ini'))
    config.set_main_option('script_location', str(root/'migrations'))
    engine = create_engine('postgresql+psycopg://'+url.split('://', 1)[1], poolclass=NullPool)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtextextended(current_database() || ':' || current_schema() || ':muse-migrations', 0))")
            config.attributes['connection'] = connection
            command.upgrade(config, 'head')
    finally:
        engine.dispose()
