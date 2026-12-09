"""Exercise a real pre-upgrade schema, not just current-schema fixtures."""
import json
import sqlite3

import pytest

from app.db import SCHEMA_SQL, _migrate_pool_sched
from app.credentials import encrypt_dict, decrypt_dict
from app.migrations import migrate


def old_database():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.executescript(SCHEMA_SQL)
    _migrate_pool_sched(conn)
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version','11')")
    return conn


def insert_old(conn, aid, session, proxy=None):
    conn.execute("INSERT INTO pool_accounts(id,cookie_enc,proxy_json,enabled,ok,created_at,updated_at) VALUES(?,?,?,?,?,datetime('now'),datetime('now'))",
                 (aid, encrypt_dict({'cookies':{'hatch_sess':session}}), json.dumps(proxy) if proxy else None, 1, 1))


def test_old_schema_upgrade_backfills_duplicates_and_encrypts_proxy():
    with old_database() as conn:
        assert 'proxy_id' not in {r[1] for r in conn.execute('PRAGMA table_info(pool_accounts)')}
        proxy = {'server':'http://example.invalid:80', 'username':'u', 'password':'secret'}
        insert_old(conn, 'a', 'same-session', proxy)
        insert_old(conn, 'b', 'same-session', proxy)
        insert_old(conn, 'c', 'different-session', {'server':'ftp://unsupported.invalid:21'})
        migrate(conn); migrate(conn)
        rows = {r['id']:dict(r) for r in conn.execute('SELECT * FROM pool_accounts')}
        assert rows['a']['auth_state'] == 'pending'
        assert rows['b']['auth_state'] == 'duplicate' and rows['b']['enabled'] == 0
        assert rows['a']['proxy_id'] == rows['b']['proxy_id']
        assert all(r['proxy_json'] is None for r in rows.values())
        assert decrypt_dict(rows['a']['cookie_enc'])['cookies']['hatch_sess'] == 'same-session'
        proxies = conn.execute('SELECT * FROM proxies').fetchall()
        assert len(proxies) == 2 and all('secret' not in r['config_enc'] for r in proxies)
        bad = conn.execute('SELECT * FROM proxies WHERE id=?', (rows['c']['proxy_id'],)).fetchone()
        assert not bad['enabled'] and bad['health'] == 'failed'
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('DELETE FROM proxies WHERE id=?', (rows['a']['proxy_id'],))
        assert conn.execute('SELECT COUNT(*) FROM schema_migrations').fetchone()[0] == 1


def test_failed_upgrade_rolls_back_schema_and_plaintext_transformation(monkeypatch):
    import app.credentials as credentials
    with old_database() as conn:
        insert_old(conn, 'a', 'session', {'server':'http://example.invalid:80', 'password':'original'})
        before = dict(conn.execute('SELECT * FROM pool_accounts').fetchone())
        def unavailable(value): raise RuntimeError('encryption failed')
        monkeypatch.setattr(credentials, 'encrypt_dict', unavailable)
        with pytest.raises(RuntimeError, match='encryption failed'):
            migrate(conn)
        assert dict(conn.execute('SELECT * FROM pool_accounts').fetchone()) == before
        assert 'proxy_id' not in {r[1] for r in conn.execute('PRAGMA table_info(pool_accounts)')}
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '11'
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name='proxies'").fetchone()


def test_runtime_secret_migration_does_not_break_values():
    with old_database() as conn:
        conn.execute("INSERT INTO app_settings(key,value) VALUES('proxies',?)", (json.dumps('http://user:password@proxy.invalid:80'),))
        conn.execute("INSERT INTO app_settings(key,value) VALUES('outbound_key_display',?)", (json.dumps('old-display'),))
        migrate(conn)
        blob = conn.execute("SELECT value FROM app_settings WHERE key='proxies'").fetchone()[0]
        assert 'password' not in blob
        assert decrypt_dict(json.loads(blob)['encrypted'])['value'] == 'http://user:password@proxy.invalid:80'
        assert conn.execute("SELECT value FROM app_settings WHERE key='outbound_key_display'").fetchone() is None
