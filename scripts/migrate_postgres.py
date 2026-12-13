"""Offline SQLite -> empty PostgreSQL. Defaults to a read-only preflight.

DATABASE_URL must point to PostgreSQL. Preserve the original encryption/session
keys. Run `python -m scripts.migrate_postgres SOURCE_DB --apply` after backup.
"""
import argparse
import json
import sqlite3
from pathlib import Path

import psycopg
from psycopg import sql

TABLES = ('proxies','api_keys','pool_accounts','pool_account_meta','account_groups',
          'account_group_members','tasks','call_logs','audit_logs','app_settings',
          'r2_accounts','object_storage_configs','media_objects','events','keepalive_jobs','keepalive_logs')
SEQUENCES = ('api_keys','call_logs','audit_logs','events','keepalive_logs')


def migrate(source: Path, url: str, *, apply=False):
    from app.database_migration import upgrade_postgres
    from app.postgres import DatabaseInstanceLock
    from app.credentials import decrypt_dict
    from app.schema_version import BASELINE_SQL, CURRENT
    if not url.startswith(('postgresql://','postgres://')): raise ValueError('目标必须为 PostgreSQL')
    if not source.is_file(): raise ValueError('源 SQLite 文件不存在')
    with sqlite3.connect(source.resolve().as_uri()+'?mode=ro', uri=True) as src:
        src.row_factory = sqlite3.Row
        src.execute('BEGIN')
        if src.execute('PRAGMA quick_check').fetchone()[0] != 'ok': raise ValueError('源数据库完整性检查失败')
        version = int(src.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0])
        if version not in (14, 15, CURRENT):
            raise ValueError('请先在备份副本上完成 SQLite 数据库升级，再执行迁移')
        source_tables = TABLES + (('media_owners',) if version >= 15 else ())
        target_tables = TABLES + ('media_owners', 'usage_baselines', 'usage_reservations')
        if version == CURRENT:
            source_tables = target_tables
        if (source.parent/'engine_tasks.json').exists() and not src.execute("SELECT 1 FROM meta WHERE key='tasks_json_migrated'").fetchone():
            raise ValueError('旧任务 JSON 尚未导入；请先用新版启动源数据库副本，完成任务迁移后再导出')
        counts = {table:src.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table in source_tables}
        # Validate the keys before writing ciphertext that would be unusable in the target.
        for table,column in (('pool_accounts','cookie_enc'),('pool_accounts','password_enc'),('proxies','config_enc'),('r2_accounts','secret_enc'),('object_storage_configs','config_enc')):
            for row in src.execute(f'SELECT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL AND "{column}"<>\'\''):
                if not decrypt_dict(row[0]): raise ValueError('当前加密密钥不能解密源凭证；请使用原始密钥')
        if not apply:
            with psycopg.connect(url) as dst:
                tables = {r[0] for r in dst.execute('SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()')}
                for table in target_tables:
                    if table in tables and dst.execute(sql.SQL('SELECT COUNT(*) FROM {}').format(sql.Identifier(table))).fetchone()[0]:
                        raise ValueError('目标存在业务数据，禁止合并或覆盖')
            return {'applied':False,'source_version':version,'counts':counts,'message':'检查通过；使用 --apply 执行，需保持原 SESSION_SECRET 和凭证密钥'}
        lock = DatabaseInstanceLock(url).acquire()
        try:
            upgrade_postgres(url)
            with psycopg.connect(url) as dst:
                dst.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE').format(sql.SQL(',').join(map(sql.Identifier,target_tables))))
                for table in target_tables:
                    if dst.execute(sql.SQL('SELECT COUNT(*) FROM {}').format(sql.Identifier(table))).fetchone()[0]:
                        raise ValueError('目标存在业务数据，禁止合并或覆盖')
                for table in source_tables:
                    rows = src.execute(f'SELECT * FROM "{table}"')
                    columns = [item[0] for item in rows.description]
                    statement = sql.SQL('INSERT INTO {} ({}) VALUES ({})').format(sql.Identifier(table),sql.SQL(',').join(map(sql.Identifier,columns)),sql.SQL(',').join(sql.Placeholder() for _ in columns))
                    with dst.cursor() as cursor:
                        while batch := rows.fetchmany(500): cursor.executemany(statement,[tuple(row) for row in batch])
                    copied = dst.execute(sql.SQL('SELECT COUNT(*) FROM {}').format(sql.Identifier(table))).fetchone()[0]
                    if copied != counts[table]: raise RuntimeError('目标行数校验失败，事务已回滚')
                if version < 16:
                    dst.execute(BASELINE_SQL)
                for table in SEQUENCES:
                    sequence = dst.execute('SELECT pg_get_serial_sequence(%s,%s)',(table,'id')).fetchone()[0]
                    if sequence:
                        maximum = dst.execute(sql.SQL('SELECT MAX(id) FROM {}').format(sql.Identifier(table))).fetchone()[0]
                        if table == 'api_keys':
                            # SQLite AUTOINCREMENT also protects deleted owner IDs.
                            seq = src.execute("SELECT seq FROM sqlite_sequence WHERE name='api_keys'").fetchone()
                            maximum = max(maximum or 0, seq[0] if seq else 0)
                        dst.execute('SELECT setval(%s,%s,%s)',(sequence,max(1,maximum or 0),bool(maximum)))
                for row in src.execute("SELECT key,value FROM meta WHERE key NOT IN ('schema_version','app')"):
                    dst.execute('INSERT INTO meta(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value',tuple(row))
            return {'applied':True,'source_version':version,'counts':counts,'message':'业务数据已事务迁入；源文件未修改'}
        finally:
            lock.release()


if __name__ == '__main__':
    from app.config import _base_settings
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    parser.add_argument('--apply',action='store_true')
    args = parser.parse_args()
    print(json.dumps(migrate(args.source,_base_settings().database_url,apply=args.apply),ensure_ascii=False,indent=2))
