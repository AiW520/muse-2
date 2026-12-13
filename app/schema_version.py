CURRENT = 16

MEDIA_OWNERS = """CREATE TABLE IF NOT EXISTS media_owners (
    filename TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL
)"""

TASK_LOG_INDEX = """CREATE INDEX IF NOT EXISTS idx_call_logs_task
                    ON call_logs(upstream_task_id) WHERE upstream_task_id IS NOT NULL"""


def migrate_media_owners(conn):
    conn.execute(MEDIA_OWNERS)
    conn.execute(TASK_LOG_INDEX)
    conn.execute("INSERT INTO schema_migrations(version) VALUES(15) ON CONFLICT(version) DO NOTHING")
    conn.execute("UPDATE meta SET value='15' WHERE key='schema_version'")


USAGE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS usage_reservations (
        operation_id TEXT PRIMARY KEY NOT NULL,
        key_id BIGINT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('image','video','stream')),
        policy_version INTEGER NOT NULL DEFAULT 1,
        accounting_day TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('reserved','unknown','released','settled')),
        reason TEXT NOT NULL DEFAULT '',
        created_at BIGINT NOT NULL,
        updated_at BIGINT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_usage_open
       ON usage_reservations(key_id,accounting_day,state) WHERE state IN ('reserved','unknown')""",
    """CREATE TABLE IF NOT EXISTS usage_baselines (
        key_id BIGINT PRIMARY KEY NOT NULL,
        quota_used BIGINT NOT NULL,
        daily_used BIGINT NOT NULL,
        daily_reset_on TEXT
    )""",
)
BASELINE_SQL = """INSERT INTO usage_baselines(key_id,quota_used,daily_used,daily_reset_on)
                  SELECT id,COALESCE(quota_used,0),COALESCE(daily_used,0),daily_reset_on
                  FROM api_keys WHERE kind='user' ON CONFLICT(key_id) DO NOTHING"""


def migrate_usage(conn):
    for sql in USAGE_SCHEMA:
        conn.execute(sql)
    if not conn.execute("SELECT 1 FROM schema_migrations WHERE version=16").fetchone():
        conn.execute(BASELINE_SQL)
        conn.execute("INSERT INTO schema_migrations(version) VALUES(16)")
    conn.execute("UPDATE meta SET value='16' WHERE key='schema_version'")
