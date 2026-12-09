"""Schema 14: immutable encrypted destinations and an expiring object ledger."""

STATEMENTS = (
    '''CREATE TABLE IF NOT EXISTS object_storage_configs (
        id TEXT PRIMARY KEY, config_enc TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 0, checked_at BIGINT,
        created_at BIGINT NOT NULL)''',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_storage_active ON object_storage_configs(active) WHERE active=1',
    '''CREATE TABLE IF NOT EXISTS media_objects (
        filename TEXT PRIMARY KEY,
        config_id TEXT NOT NULL REFERENCES object_storage_configs(id),
        object_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
        created_at BIGINT NOT NULL, expires_at BIGINT NOT NULL,
        next_cleanup_at BIGINT NOT NULL, cleanup_attempts INTEGER NOT NULL DEFAULT 0,
        bytes BIGINT NOT NULL, mime TEXT NOT NULL,
        is_probe INTEGER NOT NULL DEFAULT 0, last_error TEXT,
        deleted_at BIGINT)''',
    'CREATE INDEX IF NOT EXISTS idx_media_cleanup ON media_objects(state,next_cleanup_at)',
)


def migrate(conn):
    for statement in STATEMENTS:
        conn.execute(statement)
    conn.execute('INSERT INTO schema_migrations(version) VALUES(14) ON CONFLICT(version) DO NOTHING')
    conn.execute("UPDATE meta SET value='14' WHERE key='schema_version'")
