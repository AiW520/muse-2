"""Versioned, transactional upgrades for the existing SQLite deployment.

PostgreSQL uses its own frozen Alembic migrations; this module is SQLite-only.
"""
import hashlib
import hmac
import json


def credential_fingerprint(cookies):
    from app.config import _base_settings
    secret = _base_settings().signup_credentials_key or _base_settings().session_secret
    return hmac.new(secret.encode(), str(cookies['hatch_sess']).encode(), hashlib.sha256).hexdigest()


def _migrate(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime(\'now\')))')
    if conn.execute('SELECT 1 FROM schema_migrations WHERE version=12').fetchone():
        conn.execute("UPDATE meta SET value='12' WHERE key='schema_version'")
        return
    from app.credentials import decrypt_dict, encrypt_dict
    from app.muse_engine.browser_proxy import normalize_proxy_dict

    # Preserve existing runtime secrets without leaving plaintext settings behind.
    for setting in conn.execute("SELECT key,value FROM app_settings WHERE key IN ('admin_password','proxies','upstream_api_key')").fetchall():
        try:
            value = json.loads(setting['value'])
        except ValueError:
            value = setting['value']
        if not isinstance(value, dict) or 'encrypted' not in value:
            conn.execute('UPDATE app_settings SET value=? WHERE key=?',
                         (json.dumps({'encrypted': encrypt_dict({'value': value})}), setting['key']))
    conn.execute("DELETE FROM app_settings WHERE key='outbound_key_display'")

    conn.execute('''CREATE TABLE IF NOT EXISTS proxies (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, server TEXT NOT NULL,
        config_enc TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
        health TEXT NOT NULL DEFAULT 'unknown', latency_ms INTEGER, last_error TEXT,
        checked_at TEXT, version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at TEXT NOT NULL DEFAULT (datetime('now'))
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS account_groups (
        id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS account_group_members (
        account_id TEXT NOT NULL REFERENCES pool_accounts(id) ON DELETE CASCADE,
        group_id TEXT NOT NULL REFERENCES account_groups(id) ON DELETE CASCADE,
        PRIMARY KEY(account_id, group_id)
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL,
        action TEXT NOT NULL, object_id TEXT, detail TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )''')
    columns = {r[1] for r in conn.execute('PRAGMA table_info(pool_accounts)')}
    for name, ddl in (
        ('proxy_id', 'TEXT REFERENCES proxies(id) ON DELETE RESTRICT'),
        ('auth_state', "TEXT NOT NULL DEFAULT 'pending'"),
        ('auth_error', 'TEXT'), ('auth_checked_at', 'TEXT'),
        ('credential_fingerprint', 'TEXT'),
        ('credential_version', 'INTEGER NOT NULL DEFAULT 1'),
        ('auth_type', "TEXT NOT NULL DEFAULT 'cookie'"),
        ('workspace_json', "TEXT NOT NULL DEFAULT '{}'"),
        ('tags_json', "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if name not in columns:
            conn.execute(f'ALTER TABLE pool_accounts ADD COLUMN {name} {ddl}')
    seen = set()
    for row in conn.execute('SELECT * FROM pool_accounts ORDER BY created_at, id').fetchall():
        data = decrypt_dict(row['cookie_enc'])
        cookies = data.get('cookies') or {}
        if cookies.get('hatch_sess'):
            fp = credential_fingerprint(cookies)
            if fp in seen:
                conn.execute("UPDATE pool_accounts SET enabled=0, auth_state='duplicate', auth_error='历史重复凭证，请人工处理' WHERE id=?", (row['id'],))
            else:
                seen.add(fp)
                conn.execute('UPDATE pool_accounts SET credential_fingerprint=? WHERE id=?', (fp, row['id']))
        # Existing validation did not verify Noise: require explicit revalidation.
        if row['proxy_json']:
            try:
                proxy = normalize_proxy_dict(json.loads(row['proxy_json']))
                if not proxy:
                    raise ValueError('incomplete legacy proxy')
                server, enabled, health = proxy['server'], 1, 'unknown'
            except (ValueError, TypeError, KeyError, AttributeError):
                proxy = {'legacy_config': row['proxy_json']}
                server, enabled, health = 'invalid-legacy-proxy', 0, 'failed'
            canonical = json.dumps(proxy, sort_keys=True)
            pid = 'legacy-' + hashlib.sha256(canonical.encode()).hexdigest()[:24]
            conn.execute('INSERT OR IGNORE INTO proxies(id,name,server,config_enc,enabled,health) VALUES(?,?,?,?,?,?)',
                         (pid, '迁移的账号代理', server, encrypt_dict(proxy), enabled, health))
            conn.execute('UPDATE pool_accounts SET proxy_id=?, proxy_json=NULL WHERE id=?', (pid, row['id']))
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_pool_credential_identity ON pool_accounts(credential_fingerprint) WHERE credential_fingerprint IS NOT NULL')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_pool_proxy ON pool_accounts(proxy_id)')
    conn.execute('INSERT INTO schema_migrations(version) VALUES(12)')
    conn.execute("UPDATE meta SET value='12' WHERE key='schema_version'")


def migrate(conn):
    conn.execute('SAVEPOINT enterprise_v12')
    try:
        _migrate(conn)
        conn.execute('RELEASE SAVEPOINT enterprise_v12')
    except Exception:
        conn.execute('ROLLBACK TO SAVEPOINT enterprise_v12')
        conn.execute('RELEASE SAVEPOINT enterprise_v12')
        raise
